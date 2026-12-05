from contextlib import ExitStack
import logging
import json
from . import map
import os
import re
from pathlib import Path
import socket
import time
import threading
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone

# Import google api tools
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest

# Import application modules
from api import protocol as dmd_protocol
from api import tm_dig, tm_sdp, tm_dm, tm_ws, tm_web
from sdk.env.app import App
from sdk.env.events import ConnectEvent, DisconnectEvent, DataEvent, ConfigEvent, ObsEvent, ResponseEvent, CallbackEvent
from sdk.ipc.message import AppMessage, APIMessage
from sdk.ipc.action import Action
from sdk.ipc.tcp_client import TCPClient
from sdk.ipc.tcp_server import TCPServer
from sdk.models.base import BaseModel
from sdk.models.comms import CommunicationStatus, InterfaceType
from sdk.models.dig import DigitiserModel
from sdk.models.dsh import DishManagerModel, Feed, Capability, DishMode, PointingState
from sdk.models.fil import FilterBank
from sdk.models.obs import ACTIVE_OBSERVATION_STATES, ObsModel, ObsTransition, ObsState
from sdk.models.oda import ODAModel, ObsList, ScanStore
from sdk.models.health import HealthState
from sdk.models.launch import load_scan_store_dir
from sdk.models.scan import ScanModel, ScanState
from sdk.models.sdp import ScienceDataProcessorModel
from sdk.models.target import TargetModel, TargetConfig
from sdk.models.telescope import TelescopeModel, TelescopeConfig
from sdk.models.tm import ResourceType, AllocationState, ResourceAllocations, Allocation
from sdk.models.ui import UIDriver, UIDriverType, UIDriverList
from sdk.models.ws import WeatherStationModel, WeatherSummary
from sdk.models.web import WebServerModel
from obs.oet import ObservationExecutionTool
from obs.schedule import ScheduleRepository, ScheduleSynchronizer, POLL_TIMER, DEADLINE_PREFIX
from sdk.util import log, util
from sdk.util.timer import Timer, TimerManager
from sdk.util.xbase import XBase, XStreamUnableToExtract, XUnknownEntity, XAPIValidationFailed, XSoftwareFailure
from .web_api import WebAPIHandler

logger = logging.getLogger("tm.tm")

def _positive_int(value):
    value = int(value)
    if value < 1:
        raise ValueError("must be at least 1")
    return value

class TelescopeManager(App):

    AUTO_GAIN_TIMEOUT_MS = 40*1000 # Max time (ms) allowance for a Digitiser to resolve a single AUTO gain request

    telmodel = TelescopeModel()

    def __init__(self, app_name: str = "tm"):

        super().__init__(app_name=app_name, app_model=self.telmodel.tel_mgr.app)

        # Lock for thread-safe allocation of shared resources
        self._rlock = threading.RLock()
        self._get_ui_driver_lock()
        # Keep the last reported hardware gain while a new measurement is pending.
        # Response timestamps identify which calibration request may resolve it.
        self._pending_auto_gain_requests = {}
        self._web_connections = set()
        self._web_connections_lock = threading.Lock()

        self.web_api = tm_web.TM_WEB()
        self.web_endpoint = TCPClient(description=dmd_protocol.WEB, queue=self.get_queue(),
                                      host=self.get_args().web_host, port=self.get_args().web_port)
        self.register_interface(dmd_protocol.WEB, self.web_api, self.web_endpoint, InterfaceType.APP_APP)
        # Initialise Web application comms status.
        self.telmodel.web_svr.tm_connected = CommunicationStatus.NOT_ESTABLISHED
        self.telmodel.tel_mgr.web_connected = CommunicationStatus.NOT_ESTABLISHED

        # Observation Execution Tool is an internal component of the TM used to manage observation workflows
        self.oet = ObservationExecutionTool(telmodel=self.telmodel, tm=self)
        args = self.get_args()
        self.schedule = (None if args.no_ost else ScheduleSynchronizer(
            self, ScheduleRepository(args.ost_database, args.ost_environment), args.ost_guard_seconds))

        # Dish Manager interface
        self.dm_system = "dm"
        self.dm_api = tm_dm.TM_DM()
        # Dish Manager TCP Client
        self.dm_endpoint = TCPClient(description=self.dm_system, queue=self.get_queue(), host=self.get_args().dm_host, port=self.get_args().dm_port)
        # Register Dish Manager interface with the App
        self.register_interface(self.dm_system, self.dm_api, self.dm_endpoint, InterfaceType.APP_APP)
        # Initialise Dish Manager comms status
        self.telmodel.dsh_mgr.tm_connected = CommunicationStatus.NOT_ESTABLISHED
        self.telmodel.tel_mgr.dm_connected = CommunicationStatus.NOT_ESTABLISHED

        # Digitiser interface
        self.dig_system = "dig"
        self.dig_api = tm_dig.TM_DIG()
        # Digitiser TCP Server
        self.dig_endpoint = TCPServer(description=self.dig_system, queue=self.get_queue(), host=self.get_args().dig_host, port=self.get_args().dig_port)
        # Register Digitiser interface with the App
        self.register_interface(self.dig_system, self.dig_api, self.dig_endpoint, InterfaceType.ENTITY_DRIVER)
        # Entity drivers maintain comms status per entity, so no need to initialise comms status here
        
        # Science Data Processor interface 
        self.sdp_system = "sdp"
        self.sdp_api = tm_sdp.TM_SDP()
        # Science Data Processor TCP Client
        self.sdp_endpoint = TCPClient(description=self.sdp_system, queue=self.get_queue(), host=self.get_args().sdp_host, port=self.get_args().sdp_port)
        # Register Science Data Processor interface with the App
        self.register_interface(self.sdp_system, self.sdp_api, self.sdp_endpoint, InterfaceType.APP_APP)
        # Initialise Science Data Processor comms status
        self.telmodel.sdp.tm_connected = CommunicationStatus.NOT_ESTABLISHED
        self.telmodel.tel_mgr.sdp_connected = CommunicationStatus.NOT_ESTABLISHED

        # Weather Station interface 
        self.ws_system = "ws"
        self.ws_api = None
        self.ws_endpoint = None
        self.telmodel.wtr_stn.tm_connected = CommunicationStatus.NOT_ESTABLISHED
        self.telmodel.tel_mgr.ws_connected = CommunicationStatus.NOT_ESTABLISHED

        if self.get_args().ws_host is not None and str(self.get_args().ws_host).strip() != "":
            self.ws_api = tm_ws.TM_WS()
            # Weather Station TCP Client
            self.ws_endpoint = TCPClient(description=self.ws_system, queue=self.get_queue(), host=self.get_args().ws_host, port=self.get_args().ws_port)
            # Register Weather Station interface with the App
            self.register_interface(self.ws_system, self.ws_api, self.ws_endpoint, InterfaceType.APP_APP)
        else:
            logger.info("Telescope Manager weather station connection disabled; no --ws_host specified.")

    def add_args(self, arg_parser): 
        """ Specifies the digitiser's command line arguments.
        """
        super().add_args(arg_parser)
        arg_parser.add_argument('--ost_database', default=os.getenv('DMD_OST_DB'),
                                help='Existing OST SQLite database; uses the same default as WEB')
        arg_parser.add_argument('--ost_environment', default=os.getenv('DMD_OST_ENV', 'observatory-live'))
        arg_parser.add_argument('--ost_guard_seconds', type=_positive_int, default=5,
                                help='Stop ahead of reservation end/resource handover (default: 5 seconds)')
        arg_parser.add_argument('--no_ost', action='store_true',
                                help='Explicitly disable database scheduling and admission checks')

        arg_parser.add_argument("--web_host", type=str, required=False, help="Web Server host for TM to connect to", default="localhost")
        arg_parser.add_argument("--web_port", type=int, required=False, help="Web Server TCP port for TM to connect to", default=50004)

        arg_parser.add_argument("--web_api_threads", type=_positive_int, default=4,
                                help="Number of Waitress Web API worker threads (minimum: 1; default: 4)")

        arg_parser.add_argument("--dig_host", type=str, required=False, help="TCP server host to listen for Digitiser connections", default="localhost")
        arg_parser.add_argument("--dig_port", type=int, required=False, help="TCP server port to listen for Digitiser connections", default=50000) 

        arg_parser.add_argument("--sdp_host", type=str, required=False, help="TCP server host to connect to the Science Data Processor",default="localhost")
        arg_parser.add_argument("--sdp_port", type=int, required=False, help="TCP server port to connect to the Science Data Processor", default=50001)

        arg_parser.add_argument("--dm_host", type=str, required=False, help="TCP server host to connect to the Dish Manager", default="localhost")
        arg_parser.add_argument("--dm_port", type=int, required=False, help="TCP server port to connect to the Dish Manager", default=50002) 

        arg_parser.add_argument("--ws_host", type=str, required=False, help="TCP server host to connect to the Weather Station. Omit to disable TM Weather Station connection.", default=None)
        arg_parser.add_argument("--ws_port", type=int, required=False, help="TCP server port to connect to the Weather Station", default=50003) 
        
    def process_init(self) -> Action:
        """ Processes initialisation event on startup once all app processors are running.
            Runs in single threaded mode and switches to multi-threading mode after this method completes.
        """
        logger.debug(f"TM initialisation event")

        action = self.process_resync()

        # Start server endpoints and connect client endpoints to interfaces
        self.dm_endpoint.connect()  # Client endpoint
        self.dig_endpoint.start()   # Server endpoint
        self.sdp_endpoint.connect() # Client endpoint
        self.web_endpoint.connect() # Client endpoint; TM initiates when ready.
        if self.ws_endpoint is not None:
            self.ws_endpoint.connect()  # Client endpoint

        return action

    def process_resync(self) -> Action:

        logger.debug(f"Telescope Manager resync configuration")

        action = Action()

        # Shared observatory attributes are outside the profile directories.
        # Load completely before publishing; invalid edits retain the prior config.
        try:
            self.telmodel.config = TelescopeConfig.load_from_disk(
                input_dir=Path(__file__).resolve().parents[1] / 'config', filename='telescope.json')
            logger.info("Telescope Manager loaded observatory configuration from config/telescope.json")
        except (FileNotFoundError, ValueError, XAPIValidationFailed) as error:
            logger.warning("Could not load config/telescope.json; retaining previous observatory configuration: %s", error)

        # Config files located in ./config/<profile>/<model>.json
        input_dir = f"./config/{self.get_args().profile}"
        try:
            self.telmodel.scan_store_dir = load_scan_store_dir(profile_dir=input_dir)
        except (OSError, ValueError, XAPIValidationFailed) as error:
            logger.warning('Could not load profile archive directory: %s', error)
        filename = "UIDriverList.json"
        try:
            definitions = UIDriverList.load_from_disk(input_dir=input_dir, filename=filename)
        except (FileNotFoundError, ValueError, XAPIValidationFailed) as error:
            logger.warning("Could not load %s/%s; retaining current UI drivers: %s", input_dir, filename, error)
        else:
            self._replace_ui_drivers(definitions)
            logger.info("Loaded %s UI driver definitions from %s/%s", len(definitions.ui_drivers), input_dir, filename)

        # Load Digitiser configuration from disk
        # Config file defines initial list of digitisers to be processed by the TM
        filename = "DigitiserList.json"

        try:
            dig_store = self.telmodel.dig_store.load_from_disk(input_dir=input_dir, filename=filename)
        except FileNotFoundError:
            dig_store = None

        if dig_store is not None:
            self.telmodel.dig_store = dig_store
            logger.info(f"Telescope Manager loaded {len(dig_store.dig_list)} digitiser configurations from directory {input_dir} file {filename}")
        else:
            message = f"Telescope Manager could not load Digitiser configuration from directory {input_dir} file {filename}"
            logger.warning(self.set_last_err(message))

        scheduler = getattr(self, 'schedule', None)
        return scheduler.reconcile(action) if scheduler is not None else action

    def _get_ui_driver_lock(self):
        if not hasattr(self, '_ui_driver_lock'):
            self._ui_driver_lock = threading.RLock()
            self._disabled_ui_drivers = set()
            self._last_odt_config_snapshot = None
        return self._ui_driver_lock

    def _retire_ui_driver(self, driver):
        instance = driver.instance
        driver.instance = None
        if instance is not None:
            close = getattr(instance, 'close', None)
            if callable(close):
                try:
                    close()
                except Exception:
                    logger.exception('Could not close retired UI driver %s', driver.short_desc or driver.type.name)

    def _replace_ui_drivers(self, definitions):
        # Publishing and replacement share a lock so no retired instance is used.
        with self._get_ui_driver_lock():
            for driver in self.telmodel.tel_mgr.ui_drivers or []:
                self._retire_ui_driver(driver)
            for driver in definitions.ui_drivers:
                driver.instance = None
                driver.last_update = datetime.now(timezone.utc)
            self.telmodel.tel_mgr.ui_drivers = definitions.ui_drivers
            self._disabled_ui_drivers.clear()

    def close_ui_drivers(self):
        self._replace_ui_drivers(UIDriverList())

    def _create_ui_driver(self, driver):
        if driver.type == UIDriverType.GSHEETS:
            from ui.drivers.gsheets.gsheets_driver import GoogleSheetsDriver
            from ui.drivers.gsheets.gsheets_model import GSheetConfig
            return GoogleSheetsDriver(GSheetConfig(**(driver.config or {})))
        if driver.type == UIDriverType.CUSTOM_UI:
            from ui.drivers.web.web_driver import WebUIDriver
            return WebUIDriver(driver.config)
        raise XSoftwareFailure(f'UI driver {driver.type.name} is not supported')

    def _poll_ui_drivers(self, now=None):
        now = datetime.now(timezone.utc) if now is None else now
        with self._get_ui_driver_lock():
            for driver in self.telmodel.tel_mgr.ui_drivers or []:
                key = id(driver)
                if key in self._disabled_ui_drivers:
                    continue
                if driver.instance is None:
                    try:
                        driver.instance = self._create_ui_driver(driver)
                        # Publish on the next loop pass rather than waiting a full period.
                        driver.last_update = datetime.min.replace(tzinfo=timezone.utc)
                        logger.info('Initialised UI driver %s %s', driver.type.name, driver.short_desc or '')
                    except Exception as error:
                        self._disabled_ui_drivers.add(key)
                        logger.error('Disabled UI driver %s %s after initialisation failed: %s', driver.type.name, driver.short_desc or '', error)
                    continue
                if (now - driver.last_update).total_seconds() < driver.poll_period:
                    continue
                driver.last_update = now
                try:
                    for model in (self.telmodel.dig_store, self.telmodel.dsh_mgr, self.telmodel.sdp,
                                  self.telmodel.oda, self.telmodel.wtr_stn, self.telmodel.tel_mgr,
                                  self.telmodel.web_svr):
                        driver.instance.publish(model.to_dict())
                    odt = driver.instance.read_config('ObsList') if hasattr(driver.instance, 'read_config') else None
                    if odt and odt != self._last_odt_config_snapshot:
                        self.get_queue().put(ConfigEvent(category='ODT', old_config=self._last_odt_config_snapshot,
                            new_config=odt, timestamp=now))
                        self._last_odt_config_snapshot = odt
                except Exception:
                    logger.exception('Error publishing to UI driver %s', driver.type.name)

    def process_web_connected(self, event) -> Action:
        """ Processes Web Server connected events. """

        logger.info(f"Telescope Manager connected to Web Server: {event.remote_addr}")

        with self._web_connections_lock:
            if not self.web_endpoint.connected or event.remote_conn is not self.web_endpoint.client_socket:
                return Action()
            if hasattr(event.remote_conn, 'fileno') and event.remote_conn.fileno() < 0:
                return Action()
            self._web_connections.clear()
            self._web_connections.add(event.remote_conn)

            self.telmodel.web_svr.tm_connected = CommunicationStatus.ESTABLISHED
            self.telmodel.tel_mgr.web_connected = CommunicationStatus.ESTABLISHED
        return Action()

    def process_web_disconnected(self, event) -> Action:
        """ Processes Web Server disconnected events.
        """
        logger.info(f"Telescope Manager disconnected from Web Server: {event.remote_addr}")

        with self._web_connections_lock:
            if self.web_endpoint.connected and event.remote_conn is not self.web_endpoint.client_socket:
                return Action()
            self._web_connections.discard(event.remote_conn)

            connected = (CommunicationStatus.ESTABLISHED if self._web_connections
                         else CommunicationStatus.NOT_ESTABLISHED)
            self.telmodel.web_svr.tm_connected = connected
            self.telmodel.tel_mgr.web_connected = connected
        return Action()

    def process_web_msg(self, event, api_msg, api_call, payload) -> Action:
        """ Processes api messages received on the Web Server service access point (SAP)
            API messages are already translated and validated before being passed to this method.
        """
        logger.info(f"Telescope Manager received Web Server {api_call['msg_type']} msg, action code: {api_call['action_code']}, property: {api_call.get('property','')}")

        if (api_call['msg_type'] == dmd_protocol.MSG_TYPE_ADV
                and api_call['action_code'] == dmd_protocol.ACTION_CODE_SET
                and api_call.get('property') == dmd_protocol.PROPERTY_STATUS):
            model = WebServerModel.from_dict(api_call['value'])
            model.last_update = datetime.fromisoformat(api_msg['timestamp'].replace('Z', '+00:00'))
            with self._web_connections_lock:
                if not self.web_endpoint.connected or event.remote_conn is not self.web_endpoint.client_socket:
                    return Action()
                if hasattr(event.remote_conn, 'fileno') and event.remote_conn.fileno() < 0:
                    return Action()
                self._web_connections.clear()
                self._web_connections.add(event.remote_conn)
                model.tm_connected = CommunicationStatus.ESTABLISHED
                self.telmodel.web_svr = model
                self.telmodel.tel_mgr.web_connected = CommunicationStatus.ESTABLISHED
            return Action()

        if api_call['msg_type'] != 'req':
            return Action()
        if api_call.get('property') == tm_web.PROPERTY_MODEL:
            from web.model_snapshot import telescope_snapshot
            try:
                snapshot = telescope_snapshot(self.telmodel)
                if getattr(self, 'arg_parser', None) is not None:
                    snapshot['profile'] = self.get_args().profile
                result = ResponseEvent('success', 'Telescope model snapshot retrieved',
                                       payload=snapshot)
            except Exception:
                logger.exception('Could not build telescope model snapshot')
                result = ResponseEvent('error', 'Could not build telescope model snapshot', code='snapshot_failed')
            return Action().set_msg_to_remote(tm_web.configuration_response(api_msg, result))
        if api_call['action_code'] != 'set':
            return Action().set_msg_to_remote(tm_web.configuration_response(
                api_msg, ResponseEvent('error', 'GET configuration is not implemented', code='invalid_request')))
        value = api_call['value']
        future = Future()

        def completed(reply):
            result = reply.result()
            response = tm_web.configuration_response(api_msg, result)
            # Preserve the originating socket; never reply to a different web client.
            self.get_queue().put(CallbackEvent(
                lambda: Action().set_msg_to_remote(response), local_sap=event.local_sap,
                remote_conn=event.remote_conn, remote_addr=event.remote_addr))

        future.add_done_callback(completed)
        self.get_queue().put(ConfigEvent(
            category=value['category'], old_config=value.get('old_config'), new_config=value['config'],
            timestamp=datetime.fromisoformat(api_msg['timestamp'].replace('Z', '+00:00')),
            rsp_future=future))
        return Action()

    def _validate_web_configuration(self, event):
        """Reject invalid remote updates before mutating the live model."""
        config = event.new_config
        if not isinstance(config, dict):
            raise ValueError('Configuration must be an object')
        if event.category == 'DIG':
            if not config.get('dig_id') or self.telmodel.dig_store.get_dig_by_id(config['dig_id']) is None:
                raise ValueError('A known dig_id is required')
        elif event.category == 'DSH':
            if not config.get('dsh_id') or self.telmodel.dsh_mgr.get_dish_by_id(config['dsh_id']) is None:
                raise ValueError('A known dsh_id is required')
        elif event.category == 'ODT':
            if config.get('_type') != 'ObsList' or not isinstance(config.get('obs_list'), list):
                raise ValueError('ODT configuration requires an ObsList with an obs_list array')
        elif event.category == 'OET':
            if config.get('_type') not in ('ObservationReset', 'ObservationDelete', 'ObservationAbort', 'ObservationRestart'):
                raise ValueError('Unsupported OET operation')
            if not config.get('obs_id') or self.telmodel.oda.obs_store.get_obs_by_id(config['obs_id']) is None:
                raise ValueError('A known obs_id is required')
        else:
            raise ValueError('Unsupported configuration category')

    def process_config(self, event: ConfigEvent) -> Action:
        """ Processes configuration update events.
        """
        logger.info(f"Telescope Manager received updated configuration: {event}")

        if event.rsp_future is not None:
            self._validate_web_configuration(event)

        action = Action()

        if event.category.upper() == "DIG": # Digitiser Config Event

            # Identify the digitiser related to this configuration update
            dig_id = event.new_config.get("dig_id", None) if event.new_config is not None else None
            if dig_id is None:
                message = f"Telescope Manager received digitiser configuration update with no digitiser ID specified in the new configuration: {event.new_config}"
                logger.error(self.set_last_err(message))
                return action

            # Extract DIG specific properties (all properties except scan-only fields)
            old_dig_config = {k: v for k, v in (event.old_config or {}).items() 
                if k not in (tm_sdp.PROPERTY_SCAN_DURATION, tm_sdp.PROPERTY_SPECTRAL_RESOLUTION, tm_sdp.PROPERTY_CHANNELS)}
            new_dig_config = {k: v for k, v in (event.new_config or {}).items() 
                if k not in (tm_sdp.PROPERTY_SCAN_DURATION, tm_sdp.PROPERTY_SPECTRAL_RESOLUTION, tm_sdp.PROPERTY_CHANNELS)}

            # Update the digitiser configuration based on the received config event and trigger any necessary actions
            action = self.update_dig_configuration(old_dig_config, new_dig_config, action)

            # Extract SDP scan specific properties (all properties except Frequency Correction)
            # Scanning will be prepared seperately based on the scanning property in the DIG config
            old_scan_config = {k: v for k, v in (event.old_config or {}).items() 
                if k not in (tm_dig.PROPERTY_FREQ_CORRECTION, tm_dig.PROPERTY_SCANNING)}
            new_scan_config = {k: v for k, v in (event.new_config or {}).items() 
                if k not in (tm_dig.PROPERTY_FREQ_CORRECTION, tm_dig.PROPERTY_SCANNING)}
            
            dish = self.telmodel.dsh_mgr.get_dish_by_dig_id(dig_id)
            dsh_id = dish.dsh_id if dish is not None else None

            dig_scanning = event.new_config.get(tm_dig.PROPERTY_SCANNING, None) if event.new_config is not None else None    
            scanning = map.get_property_name_value(tm_dig.PROPERTY_SCANNING, dig_scanning)[1] if dig_scanning is not None else None

            # Generate an observation ID flagged as user-initiated (USR) for this scan based on the current datetime and dish/digitiser id
            obs_id = f"USR-{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H%MZ')}-" + f"{dsh_id if dsh_id is not None else dig_id}"
            new_scan_config["obs_id"] = obs_id

            # If scanning is turned on we need to provide the observation id and tgt_idx and freq_scan
            if scanning is not None:
                new_scan_config["scanning"] = {'obs_id': obs_id, 'tgt_idx': 0, 'freq_scan': 0} if scanning else scanning

            # SDP scan_config expects a concrete numeric gain. When gain is AUTO/AUTO<n>, defer the
            # gain update until the digitiser returns a resolved gain value.
            if TargetConfig.is_auto_gain_token(new_scan_config.get("gain")):
                logger.info(f"Telescope Manager deferring SDP scan_config gain update for digitiser {dig_id} " + \
                            "until auto gain is resolved.")
                new_scan_config.pop("gain", None)
            
            old_sdp_config = {}
            new_sdp_config = {}
   
            new_sdp_config['scan_config'] = new_scan_config
            new_sdp_config['sdp_id'] = self.telmodel.sdp.sdp_id

            # Update the SDP configuration based on the received config event and trigger any necessary actions
            action = self.update_sdp_configuration(old_sdp_config, new_sdp_config, action) 

        elif event.category.upper() == "DSH": # Scheduler Config Event
            action = self.update_dsh_configuration(event.old_config, event.new_config, action)

        elif event.category.upper() == "ODT": # Observation Design Tool Config Event
            # Explicit merge: an incoming list never deletes unrelated work.
            odt = ObsList.from_dict(event.new_config)
            scheduler = getattr(self, 'schedule', None)
            with scheduler.lock if scheduler is not None else self._get_ui_driver_lock():
                incoming = odt.obs_list
                ids = [obs.obs_id for obs in incoming]
                if any(not identifier for identifier in ids) or len(set(ids)) != len(ids):
                    raise ValueError('Injected observations require unique, nonempty obs_id values')
                for obs in incoming:
                    if obs.obs_state != ObsState.EMPTY:
                        raise ValueError('Only new EMPTY observations can be submitted')
                    existing = self.telmodel.oda.obs_store.get_obs_by_id(obs.obs_id)
                    if scheduler is not None and obs.obs_id in scheduler.managed:
                        raise ValueError('Edit scheduled observations through OST')
                    if scheduler is not None and obs.obs_id in scheduler.admitted:
                        raise ValueError('An admitted observation cannot be replaced')
                    if existing and existing.obs_state != ObsState.EMPTY:
                        raise ValueError('An executing or historical observation cannot be replaced')
                for obs in incoming:
                    existing = self.telmodel.oda.obs_store.get_obs_by_id(obs.obs_id)
                    if existing:
                        self.oet._deleted_observations[id(existing)] = existing
                        self.telmodel.oda.obs_store.obs_list.remove(existing)
                    # Reservation provenance is supplied by OST, not by manual injection.
                    obs.booking_id, obs.booking_title = None, ''
                    self.telmodel.oda.obs_store.obs_list.append(obs)
                self.oet.start_next_obs_timer(action)

        elif event.category.upper() == "OET": # Observation Execution Tool Event
            _type = event.new_config.get("_type", None) if event.new_config is not None else None

            operations = {'ObservationDelete': 'delete', 'ObservationAbort': 'abort', 'ObservationRestart': 'restart'}
            if _type in operations:
                action = self.oet.control_observation(event.new_config.get('obs_id'), operations[_type], action)
            elif _type == "ObservationReset":
                obs_id = event.new_config.get("obs_id", None) if event.new_config is not None else None
                obs = self.telmodel.oda.obs_store.get_obs_by_id(obs_id) if obs_id is not None else None
                logger.info(f"Reset observation requested for observation ID: {obs_id}\n{event.new_config}")

                # If the related observation was identified, trigger the workflow to move to ABORT
                if obs is not None:
                    action.set_obs_transition(obs=obs, transition=ObsTransition.RESET)

        else:
            logger.warning(f"Telescope Manager received unknown config event category {event.category}. Ignoring event.\n{event}")

        return action

    def process_obs_event(self, event: ObsEvent) -> Action:
        """ Defer workflow transitions on observations to the Observation Execution Tool (OET).
            Returns an Action object with actions to be performed.
        """
        return self.oet.process_obs_event(event)

    def process_dm_connected(self, event) -> Action:
        """ Processes Dish Manager connected events.
        """
        logger.info(f"Telescope Manager connected to Dish Manager: {event.remote_addr}")

        self.telmodel.dsh_mgr.tm_connected = CommunicationStatus.ESTABLISHED
        self.telmodel.tel_mgr.dm_connected = CommunicationStatus.ESTABLISHED

        action = Action()
        return action

    def process_dm_disconnected(self, event) -> Action:
        """ Processes Dish Manager disconnected events.
        """
        logger.info(f"Telescope Manager disconnected from Dish Manager: {event.remote_addr}")

        self.telmodel.dsh_mgr.tm_connected = CommunicationStatus.NOT_ESTABLISHED
        self.telmodel.tel_mgr.dm_connected = CommunicationStatus.NOT_ESTABLISHED

        return self.abort_observations()

    @staticmethod
    def _set_tgt_acquisition(obs, dish) -> bool:
        """Set the target acquisition datetime and actual Alt/Az for an observation.

        Acquisition values are copied to every scan for the acquired target and
        are not replaced by later Dish Manager status updates.

        :param obs: The observation model.
        :param dish: The dish model.
        :return: True if acquisition data was set on at least one scan.
        """
        if obs is None or dish is None:
            return False

        target = dish.target
        if target is None or target.obs_id != obs.obs_id:
            return False

        target_scan_set = obs.get_target_scan_set_by_index(target.tgt_idx)
        if target_scan_set is None:
            return False

        tgt_acq_dt = dish.tgt_acq_dt
        if not isinstance(tgt_acq_dt, datetime):
            return False

        pointing_altaz = dish.pointing_altaz
        tgt_acq_altaz = None
        if isinstance(pointing_altaz, dict):
            alt = pointing_altaz.get("alt")
            az = pointing_altaz.get("az")
            if isinstance(alt, (int, float)) and isinstance(az, (int, float)):
                tgt_acq_altaz = {"alt": float(alt), "az": float(az)}

        updated = False
        for scan in target_scan_set.scans:
            if scan is None or scan.load:
                continue
            scan_updated = False
            if scan.tgt_acq_dt is None:
                scan.tgt_acq_dt = tgt_acq_dt
                if tgt_acq_altaz is not None:
                    scan.tgt_acq_altaz = dict(tgt_acq_altaz)
                scan_updated = True
            if scan_updated:
                scan.last_update = datetime.now(timezone.utc)
                updated = True

        return updated

    def process_dm_msg(self, event, api_msg: dict, api_call: dict, payload: bytearray) -> Action:
        """ Processes api messages received on the Dish Manager service access point (SAP)
            API messages are already translated and validated before being passed to this method.
        """
        logger.info(f"Telescope Manager received Dish Manager {api_call['msg_type']} msg, action code: {api_call['action_code']}, property: {api_call.get('property','')}")
        
        action = Action()

        # Extract datetime, dish id from API message and lookup Dish Model
        dt = api_msg.get("timestamp")
        dsh_id = api_msg.get("entity", None) 
        dsh_model = self.telmodel.dsh_mgr.get_dish_by_id(dsh_id) if dsh_id is not None and dsh_id != "" else None

        # Identify the related observation if the API message contains an obs_data field with an obs_id
        obs_data = api_call.get('obs_data', None)
        obs_id = obs_data.get('obs_id', None) if obs_data is not None and isinstance(obs_data, dict) else None
        obs = self.telmodel.oda.obs_store.get_obs_by_id(obs_id) if obs_id is not None else None

        # If the Dish ID is specified in the API message but not found in the Dish Manager model, raise an exception
        if dsh_id is not None and dsh_model is None:
            message = f"Telescope Manager received Dish Manager API message for unknown dish {dsh_id}.\n{api_call}"
            raise XUnknownEntity(self.set_last_err(message))
        
        # If the api call indicates that an error occured
        if api_call.get('status','') != dmd_protocol.STATUS_SUCCESS:

            msg_type = api_call.get('msg_type', 'message')
            message_kind = "response" if msg_type == dmd_protocol.MSG_TYPE_RSP else "advice" if msg_type == dmd_protocol.MSG_TYPE_ADV else "message"
            message_scope = f"for dish {dsh_id}" if dsh_id is not None else "for the Dish Manager"
            message = f"Telescope Manager received error {message_kind} from Dish Manager {message_scope}."
            if api_call.get('message'):
                message += f" {api_call['message']}"
            logger.error(message)

            # Note that the dsh_model can be None for some error messages (e.g. a status update message)
            if dsh_model is not None:
                dsh_model.mode = DishMode.UNKNOWN # Set dish mode to UNKNOWN to force safe recovery
                dsh_model.last_err_msg = api_call['message'] if 'message' in api_call else dsh_model.last_err_msg
                dsh_model.last_err_dt = datetime.fromisoformat(dt) if dt is not None else datetime.now(timezone.utc)
                
            # If the related observation was identified, trigger the workflow to move to ABORT
            if obs is not None and obs.obs_state in ACTIVE_OBSERVATION_STATES:
                action.set_obs_transition(obs=obs, transition=ObsTransition.ABORT, error_message=message)
            elif obs is not None:
                logger.debug("Ignoring Dish Manager error for inactive observation %s (state %s).",
                             obs.obs_id, obs.obs_state.name)

        # If the api call does not indicate that an error occured
        elif api_call.get('status','') == dmd_protocol.STATUS_SUCCESS:

            # If the api call is a dish mode set property rsp message, update the Dish Model
            if api_call.get('property','') == tm_dm.PROPERTY_MODE:
                dsh_model.mode = DishMode(api_call['value']) if api_call['value'] is not None else None

            # If the api call is a capability state set property rsp message, update the Dish Model
            elif api_call.get('property','') == tm_dm.PROPERTY_CAPABILITY:
                dsh_model.capability = Capability(api_call['value']) if api_call['value'] is not None else None

            elif api_call.get('property','') == tm_dm.PROPERTY_SCAN_START:
                logger.info("Dish %s acknowledged scheduled offset start: %s", dsh_id, api_call.get('value'))

            # If the api call is a target set property rsp message, update the Dish Model
            elif api_call.get('property','') == tm_dm.PROPERTY_TARGET:
                dsh_model.target = TargetModel.from_dict(api_call['value']) if api_call['value'] is not None and isinstance(api_call['value'], dict) else None
                dsh_model.tgt_id = dsh_model.target.obs_id + f"-{dsh_model.target.tgt_idx}" if dsh_model.target is not None else None
                dsh_model.mode = DishMode.OPERATE if dsh_model.target is not None else DishMode.STANDBY_FP

                if dsh_model.target is not None:
                    # A successful target response updates the target immediately, before the
                    # periodic Dish Manager status snapshot arrives. Do not retain a stale
                    # READY/TRACK/SCAN state for the new target, but also do not infer SLEW: the
                    # response does not report the physical pointing state. UNKNOWN is a legal
                    # temporary transition from every pointing state and keeps sky acquisition
                    # gated until an authoritative Dish Manager status update arrives.
                    target_acquired = isinstance(api_call.get('obs_data'), dict)
                    if target_acquired:
                        dsh_model.pointing_state = PointingState.READY
                    else:
                        dsh_model.pointing_state = PointingState.UNKNOWN

                        # If slew information is provided, record the estimated target acquisition datetime in the Dish Manager model. 
                        # This is used to determine when the dish is expected to acquire the target and can be used to extend the observation timeout.
                        slew = api_call.get('slew', None)
                        if slew is not None and isinstance(slew, dict):

                            estimated_tgt_acq_dt = slew.get("estimated_tgt_acq_dt", None)

                            dsh_model.tgt_acq_dt = (
                                datetime.fromisoformat(estimated_tgt_acq_dt.replace("Z", "+00:00"))
                                if estimated_tgt_acq_dt is not None else None
                            )

                    # A target acknowledgement must wake the configuration workflow even when the dish
                    # has not yet acquired the target and the response therefore has no obs_data. This is
                    # especially important for LOAD scans, which may proceed while the dish is moving.
                    if obs is None:
                        obs_id = dsh_model.target.obs_id
                        obs = self.telmodel.oda.obs_store.get_obs_by_id(obs_id) if obs_id is not None else None

            # If the api call is a status update message, update the Dish Manager model
            elif api_call.get('property','') == dmd_protocol.PROPERTY_STATUS:
                logger.debug(f"Telescope Manager received Dish Manager STATUS update: {api_call['value']}")
                self.telmodel.dsh_mgr = DishManagerModel.from_dict(api_call['value']) if api_call['value'] is not None else None

                # The status payload replaces the complete Dish Manager model, so
                # refresh the local dish reference before reading acquisition data.
                # The previous reference still points at the pre-update model and
                # may contain the estimated, rather than actual, acquisition time.
                updated_dishes = (
                    self.telmodel.dsh_mgr.dish_store.dish_list
                    if self.telmodel.dsh_mgr is not None
                    and self.telmodel.dsh_mgr.dish_store is not None
                    else []
                )
                dsh_model = next(
                    (dish for dish in updated_dishes if dish.dsh_id == dsh_id),
                    None,
                )

                # A successful Dish Manager status advice with observation data is emitted immediately after READY transitions to TRACK or SCAN. 
                # Preserve this transition epoch before the acquisition workflow starts configuring the digitiser/SDP scans.
                if obs is not None:
                    self._set_tgt_acquisition(obs, dsh_model)

                msg = api_call.get('message')
                if msg is not None and "weather alarm" in msg.lower():

                    # Abort observations if a dish weather alarm is active to allow for safe recovery 
                    active_dsh_alarms = [dsh for dsh in self.telmodel.dsh_mgr.dish_store.dish_list if dsh.weather_alarm == True]

                    for dsh in active_dsh_alarms:
                        affected_observations = [
                            obs
                            for obs in self.telmodel.oda.obs_store.obs_list
                            if obs.dsh_id == dsh.dsh_id
                            and obs.obs_state in ACTIVE_OBSERVATION_STATES
                        ]
                        for obs in affected_observations:
                            message = f"Telescope Manager detected active weather alarm on dish {dsh.dsh_id} for observation {obs.obs_id}. Aborting affected observation for safe recovery."
                            logger.error(self.set_last_err(message))
                            action.set_obs_transition(obs=obs, transition=ObsTransition.ABORT, error_message=message)
            # If the api call is a response to a pointing request, update the scan model with the pointing reference points
            elif api_call.get('property','') == tm_dm.PROPERTY_POINTING:
                echo_data = api_msg.get("echo_data")
                if (isinstance(echo_data, dict) and echo_data.get("client") == "APIMessage"):
                    echo_data = echo_data.get("echo_data")

                scan_id = echo_data.get("scan_id") if isinstance(echo_data, dict) else None
                pointing_data = api_call.get("value")

                obs = scan = None
                obs_store = self.telmodel.oda.obs_store
                if isinstance(scan_id, str):
                    # Scan ids end with target/frequency/iteration indices;
                    # everything before those three fields is the observation
                    # id. Looking up that observation directly prevents scans
                    # with identical indices in older observations from being
                    # selected.
                    scan_id_parts = scan_id.rsplit("-", 3)
                    if len(scan_id_parts) == 4:
                        obs = obs_store.get_obs_by_id(scan_id_parts[0])
                        scan = obs.get_target_scan_by_id(scan_id) if obs is not None else None

                if scan is None:
                    logger.warning("Telescope Manager could not associate Dish Manager pointing response with scan id %s.", scan_id)
                elif not isinstance(pointing_data, list) or len(pointing_data) != 2:
                    logger.warning("Telescope Manager received invalid pointing response for scan %s: expected two pointing records.",scan_id)
                else:
                    pointing_refs = []
                    for point in pointing_data:
                        pointing_ref = self._normalise_scan_pointing_ref(point)
                        if pointing_ref is None:
                            pointing_refs = []
                            break
                        pointing_refs.append(pointing_ref)

                    if len(pointing_refs) == 2:
                        scan.pointing_refs = pointing_refs
                        scan.last_update = datetime.now(timezone.utc)
                        self._save_scan_metadata(scan)
                        logger.info("Telescope Manager added start and end pointing references to scan %s metadata.",scan_id)
                    else:
                        logger.warning("Telescope Manager did not update scan %s metadata because the pointing response contained an invalid record.", scan_id)

            # Dish configuration is staged: for example, a dish must enter CONFIG
            # mode before OET can send its target. Every successful observation-
            # associated configuration response must therefore wake the workflow
            # so it can evaluate and send the next stage. Status advice can also
            # report target acquisition and must prompt the same re-evaluation.
            # Pointing GET responses are scan-metadata replies, not configuration
            # progress, and are intentionally excluded.
            property_name = api_call.get('property', '')
            configuration_progress = (
                (
                    api_call.get('msg_type') == dmd_protocol.MSG_TYPE_RSP
                    and property_name in {
                        tm_dm.PROPERTY_MODE,
                        tm_dm.PROPERTY_CAPABILITY,
                        tm_dm.PROPERTY_TARGET,
                    }
                )
                or property_name == dmd_protocol.PROPERTY_STATUS
            )
            abort_queued = any(
                transition.get_obs() is obs
                and transition.get_transition() == ObsTransition.ABORT
                for transition in action.obs_transitions
            )
            configure_queued = any(
                transition.get_obs() is obs
                and transition.get_transition() == ObsTransition.CONFIGURE_RESOURCES
                for transition in action.obs_transitions
            )
            if (configuration_progress
                and obs is not None
                and obs.obs_state == ObsState.CONFIGURING
                and not abort_queued
                and not configure_queued
            ):
                logger.info("Telescope Manager received Dish Manager configuration progress for observation %s via property %s.", obs.obs_id, property_name)
                action.set_obs_transition(obs=obs, transition=ObsTransition.CONFIGURE_RESOURCES)

            # Update the last update timestamp on the Dish Manager model
            self.telmodel.dsh_mgr.last_update = datetime.fromisoformat(dt) if dt else datetime.now(timezone.utc)

        # If the api call is a rsp message, stop the corresponding retry timers
        if api_call['msg_type'] == dmd_protocol.MSG_TYPE_RSP:
            if dt is not None and dsh_id is not None: # Do not set this to None (it breaks things !)
                action.set_timer_action(Action.Timer(name=f"{dsh_id}_req_timer_retry:{dt}", timer_action=Action.Timer.TIMER_STOP))
                action.set_timer_action(Action.Timer(name=f"{dsh_id}_req_timer_final:{dt}", timer_action=Action.Timer.TIMER_STOP))

        return action

    def process_ws_connected(self, event) -> Action:
        """ Processes Weather Station connected events.
        """
        logger.info(f"Telescope Manager connected to Weather Station: {event.remote_addr}")

        self.telmodel.wtr_stn.tm_connected = CommunicationStatus.ESTABLISHED
        self.telmodel.tel_mgr.ws_connected = CommunicationStatus.ESTABLISHED

        action = Action()
        return action

    def process_ws_disconnected(self, event) -> Action:
        """ Processes Weather Station disconnected events.
        """
        logger.info(f"Telescope Manager disconnected from Weather Station: {event.remote_addr}")

        self.telmodel.wtr_stn.tm_connected = CommunicationStatus.NOT_ESTABLISHED
        self.telmodel.tel_mgr.ws_connected = CommunicationStatus.NOT_ESTABLISHED

        action = Action()
        return action

    def process_ws_msg(self, event, api_msg: dict, api_call: dict, payload: bytearray) -> Action:
        """ Processes api messages received on the Weather Station service access point (SAP)
            API messages are already translated and validated before being passed to this method.
        """
        logger.info(f"Telescope Manager received Weather Station {api_call['msg_type']} msg, action code: {api_call['action_code']}, property: {api_call.get('property','')}")
        
        action = Action()
    
        # Extract datetime, weather station id from API message
        dt = api_msg.get("timestamp")
        ws_id = api_msg.get("entity", None) 

        # If the api call indicates that an error occured
        if api_call.get('status','') == dmd_protocol.STATUS_ERROR:

            message = f"Telescope Manager received error response from Weather Station for station {ws_id}.\n{api_call}"
            logger.error(self.set_last_err(message))

            self.telmodel.wtr_stn.last_err_msg = api_call['message'] if 'message' in api_call else self.telmodel.wtr_stn.last_err_msg
            self.telmodel.wtr_stn.last_err_dt = datetime.fromisoformat(dt) if dt is not None else datetime.now(timezone.utc)

        # If the api call does not indicate that an error occured
        elif api_call.get('status','') != dmd_protocol.STATUS_ERROR:

              # If the api call is a status update message, update the Dish Manager model
            if api_call.get('property','') == dmd_protocol.PROPERTY_STATUS:
                logger.debug(f"Telescope Manager received Weather Station STATUS update: {api_call['value']}")
                self.telmodel.wtr_stn = WeatherStationModel.from_dict(api_call['value']) if api_call['value'] is not None else None

        # Update the last update timestamp on the Weather Station model
        self.telmodel.wtr_stn.last_update = datetime.fromisoformat(dt) if dt else datetime.now(timezone.utc)

        # If the api call is a rsp message, stop the corresponding retry timers
        if api_call['msg_type'] == dmd_protocol.MSG_TYPE_RSP:
            if dt is not None and ws_id is not None: # Do not set this to None (it breaks things !)
                action.set_timer_action(Action.Timer(name=f"{ws_id}_req_timer_retry:{dt}", timer_action=Action.Timer.TIMER_STOP))
                action.set_timer_action(Action.Timer(name=f"{ws_id}_req_timer_final:{dt}", timer_action=Action.Timer.TIMER_STOP))

        return action
  
    def get_dig_entity(self, event) -> (str, BaseModel):
        """ Determines the digitiser entity ID based on the remote address of a ConnectEvent, DisconnectEvent, or DataEvent.
            Returns a tuple of the entity ID and entity if found, else None, None.
        """
        remote_addr = event.remote_addr[0] if event.remote_addr else 'None'
        logger.debug(f"Telescope Manager finding digitiser entity ID for remote address: {remote_addr}")

        for digitiser in self.telmodel.dig_store.dig_list:

            if isinstance(digitiser.app.arguments, dict) and "local_host" in digitiser.app.arguments:

                if digitiser.app.arguments["local_host"] == remote_addr:
                    logger.debug(f"Telescope Manager found digitiser entity ID: {digitiser.dig_id} for remote address: {remote_addr}")
                    return digitiser.dig_id, digitiser
            else:
                message = f"Telescope Manager digitiser {digitiser.dig_id} is not configured with a valid local_host argument to match against remote address: {remote_addr}"
                logger.warning(self.set_last_err(message))

        return None, None

    def process_dig_entity_connected(self, event, entity) -> Action:
        """ Processes Digitiser connected events.
        """
        logger.info(f"Telescope Manager connected to Digitiser entity on {event.remote_addr}")
        digitiser: DigitiserModel = entity if entity is not None and isinstance(entity, DigitiserModel) else None

        action = Action()

        if digitiser is not None:
            digitiser.tm_connected = CommunicationStatus.ESTABLISHED
            digitiser.last_update = datetime.now(timezone.utc)

        return action

    def process_dig_entity_disconnected(self, event, entity) -> Action:
        """ Processes Digitiser disconnected events.
        """
        logger.info(f"Telescope Manager disconnected from Digitiser entity on {event.remote_addr}\n{entity}")
        digitiser: DigitiserModel = entity if entity is not None and isinstance(entity, DigitiserModel) else None

        if digitiser is not None:
            digitiser.tm_connected = CommunicationStatus.NOT_ESTABLISHED
            digitiser.last_update = datetime.now(timezone.utc)

            # Abort all ongoing observations that are using this digitiser
            return self.abort_observations(dig_id=digitiser.dig_id)

    def process_dig_entity_msg(self, event, api_msg: dict, api_call: dict, payload: bytearray, entity: BaseModel) -> Action:
        """ Processes api messages received on the Digitiser service access point (SAP)
            API messages are already translated and validated before being passed to this method.
        """
        logger.info(f"Telescope Manager received digitiser {api_call['msg_type']} msg, action code: {api_call['action_code']}, " + \
                    f"property {api_call.get('property','')} on entity: {api_msg['entity']}")

        digitiser: DigitiserModel = entity

        # If the Digitiser entity could not be identified, raise an exception
        if digitiser is None:
            message = f"Telescope Manager received Digitiser API message for unknown (None) digitiser.\n{api_call}"
            raise XUnknownEntity(self.set_last_err(message))

        action = Action()

        dt = api_msg.get("timestamp")
        if dt is not None:
            # Stop the corresponding retry timers
            action.set_timer_action(Action.Timer(name=f"{digitiser.dig_id}_req_timer_retry:{dt}", timer_action=Action.Timer.TIMER_STOP))
            action.set_timer_action(Action.Timer(name=f"{digitiser.dig_id}_req_timer_final:{dt}", timer_action=Action.Timer.TIMER_STOP))

        # If the api call indicates that an error occured
        if api_call.get('status','') == dmd_protocol.STATUS_ERROR:

            pending_gains = getattr(self, "_pending_auto_gain_requests", {})
            if dt is not None and pending_gains.get(digitiser.dig_id) == dt:
                pending_gains.pop(digitiser.dig_id)

            # An error status advice/response can carry the Digitiser's latest
            # model, for example after its SDR disconnects during a scan.
            if (
                api_call.get('property', '') == dmd_protocol.PROPERTY_STATUS
                and isinstance(api_call.get('value'), dict)
            ):
                digitiser.update_from_model(
                    DigitiserModel.from_dict(api_call['value'])
                )
            
            message = f"Digitiser {digitiser.dig_id}: {api_call.get('message') or 'Unspecified digitiser error.'}"
            logger.error(f"Telescope Manager received error response from Digitiser {digitiser.dig_id}.\n{api_call}")

            # If the message contains additional observation data, trigger the observation workflow
            obs_data = api_call.get('obs_data', None)
            obs_id = obs_data.get('obs_id', None) if obs_data is not None and isinstance(obs_data, dict) else None
            obs = self.telmodel.oda.obs_store.get_obs_by_id(obs_id) if obs_id is not None else None
                
            # If the related observation was identified, trigger the workflow to move to ABORT
            if obs is not None and obs.obs_state in ACTIVE_OBSERVATION_STATES:
                action.set_obs_transition(obs=obs, transition=ObsTransition.ABORT, error_message=message)
            elif obs is not None:
                logger.info(
                    "Telescope Manager ignoring Digitiser error for observation %s "
                    "because it is no longer active (state %s).",
                    obs.obs_id,
                    obs.obs_state.name,
                )

        # If the api call does not indicate that an error occured
        elif api_call.get('status','') != dmd_protocol.STATUS_ERROR:

            obs_data = api_call.get('obs_data', None)
            if obs_data is not None and isinstance(obs_data, dict):
                obs_data = dict(obs_data)
            obs_id = obs_data.get('obs_id', None) if obs_data is not None and isinstance(obs_data, dict) else None
            sdp_config_update_pending = False
            auto_gain_resolved = False

            # If the api call is a successful method response, handle it separately from property updates
            if api_call.get('action_code') == tm_dig.ACTION_CODE_METHOD:
                method = api_call.get('method')

                if method in [tm_dig.METHOD_GET_AUTO_GAIN, tm_dig.METHOD_SET_AUTO_GAIN]:
                    pending_gains = getattr(self, "_pending_auto_gain_requests", {})
                    if (
                        api_call.get('msg_type') != dmd_protocol.MSG_TYPE_RSP
                        or api_call.get('status') != dmd_protocol.STATUS_SUCCESS
                        or dt is None
                        or pending_gains.get(digitiser.dig_id) != dt
                    ):
                        logger.info(
                            "Telescope Manager ignoring unmatched auto gain result from Digitiser %s at %s.",
                            digitiser.dig_id, dt,
                        )
                        return action
                    gain_value = api_call.get('value')
                    if gain_value is not None:
                        pending_gains.pop(digitiser.dig_id)
                        digitiser.gain = float(gain_value)
                        logger.info(f"Telescope Manager received Digitiser auto gain result: {digitiser.gain} dB")

                        gain_token = obs_data.get('gain') if obs_data is not None else None
                        if TargetConfig.is_auto_gain_token(gain_token):
                            obs_data['gain'] = digitiser.gain
                            obs = self.telmodel.oda.obs_store.get_obs_by_id(obs_id) if obs_id is not None else None
                            self._apply_auto_gain_to_current_target(obs, digitiser.gain, gain_token)
                            auto_gain_resolved = True
                            if self.telmodel.sdp is not None:
                                sdp_dig = self.telmodel.sdp.dig_store.get_dig_by_id(digitiser.dig_id)
                                old_sdp_config = {
                                    'scan_config': {
                                        'dig_id': digitiser.dig_id,
                                        'obs_id': obs_id,
                                        'gain': sdp_dig.gain if sdp_dig is not None else None,
                                    }
                                }
                                new_sdp_config = {
                                    'sdp_id': self.telmodel.sdp.sdp_id,
                                    'obs_id': obs_id,
                                    'scan_config': {
                                        'dig_id': digitiser.dig_id,
                                        'obs_id': obs_id,
                                        'gain': digitiser.gain,
                                    },
                                }
                                pending_msg_count = len(action.msgs_to_remote)
                                action = self.update_sdp_configuration(old_sdp_config, new_sdp_config, action)
                                sdp_config_update_pending = len(action.msgs_to_remote) > pending_msg_count
                    else:
                        message = f"Telescope Manager received Digitiser {digitiser.dig_id} auto gain response without a gain value for observation {obs_id}."
                        logger.warning(self.set_last_err(message))
                else:
                    logger.info(f"Telescope Manager received Digitiser method response: {method} = {api_call.get('value')}")

            # Else if the api call is a status update message, update the Digitiser model
            elif api_call.get('property','') == dmd_protocol.PROPERTY_STATUS:
                logger.debug(f"Telescope Manager received Digitiser STATUS update: {api_call['value']}")
                digitiser.update_from_model(DigitiserModel.from_dict(api_call['value']))

            elif api_call.get('property','') == tm_dig.PROPERTY_SDP_COMMS:
                digitiser.sdp_connected = CommunicationStatus(api_call['value'])

            elif api_call.get('property','') in digitiser.schema.schema:
                try:
                    logger.info(f"Telescope Manager received Digitiser property update: {api_call['property']} = {api_call['value']}")
                    
                    property_name = api_call.get('property','')
                    value = api_call['value']
                    setattr(digitiser, property_name, value)
                except (XAPIValidationFailed, XSoftwareFailure) as e:
                    message = f"Telescope Manager failed to set attribute {api_call.get('property','')} on Digitiser {digitiser.dig_id} due to validation error: {e}"
                    logger.error(self.set_last_err(message))
                    return action
            else:
                message = f"Telescope Manager received unknown Digitiser property update: {api_call.get('property')} from {digitiser.dig_id}"
                logger.warning(self.set_last_err(message))
                return action

            # If the api call is a rsp message
            if api_call['msg_type'] == dmd_protocol.MSG_TYPE_RSP:

                # If the status update message contains additional observation data, extract the related observation 
                obs = self.telmodel.oda.obs_store.get_obs_by_id(obs_id) if obs_id is not None else None

                # If the observation was identified and is in CONFIGURING state, trigger a review of the configuration updates
                if obs is not None:

                    config_mismatched = False

                    # Check for remaining mismatches between desired and current configuration properties
                    for config_key, new_value in obs_data.items():
                        
                        if config_key in digitiser.schema.schema:
                            current_value = getattr(digitiser, config_key, None)

                            if current_value != new_value:
                                # A numeric hardware gain can predate this request.
                                # Only the matching method response replaces the
                                # AUTO token with its measured value above.
                                config_mismatched = True
                                if config_key == 'gain' and TargetConfig.is_auto_gain_token(new_value):
                                    logger.info(
                                        "Telescope Manager waiting for Digitiser %s auto gain result for observation %s, token %s.",
                                        digitiser.dig_id, obs_id, new_value,
                                    )
                                else:
                                    logger.info(f"Telescope Manager identified mismatch between desired and current configuration for observation {obs_id}" + 
                                    f" on digitiser {digitiser.dig_id} for property {config_key}.\nCurrent value: {current_value}\nDesired value: {new_value}")
                                break

                    # Recheck after calibration even if a temporary load-state
                    # snapshot still differs. OET will resolve remaining changes.
                    if obs.obs_state == ObsState.CONFIGURING and (auto_gain_resolved or not config_mismatched):
                        if sdp_config_update_pending:
                            logger.info(f"Telescope Manager waiting for Science Data Processor to acknowledge resolved gain " + \
                                        f"before advancing observation {obs_id}.")
                        else:
                            if auto_gain_resolved:
                                logger.info(f"Telescope Manager rechecking configuration for observation {obs_id} after resolving Digitiser {digitiser.dig_id} auto gain.")
                            else:
                                logger.info(f"Telescope Manager configuration update for observation {obs_id} has been applied successfully by Digitiser {digitiser.dig_id}.")
                            action.set_obs_transition(obs=obs, transition=ObsTransition.CONFIGURE_RESOURCES)

        # Update Telescope Model timestamps based on received Digitiser api_call
        self.telmodel.dig_store.last_update = datetime.fromisoformat(dt) if dt else datetime.now(timezone.utc)
        digitiser.last_update = datetime.fromisoformat(dt) if dt else datetime.now(timezone.utc)

        return action

    def _apply_auto_gain_to_current_target(self, obs: ObsModel, gain: float, gain_token=None):
        """Store the resolved AUTO gain on every scan for the current target config."""
        if obs is None or gain is None:
            return

        target_scan_set = obs.get_current_tgt_scan_set()
        if target_scan_set is None:
            message = f"Telescope Manager could not find current target scan set for observation {obs.obs_id} to apply auto gain {gain}."
            logger.warning(self.set_last_err(message))
            return

        token = gain_token.upper() if TargetConfig.is_auto_gain_token(gain_token) else None
        if token is not None and token != "AUTO":
            obs.auto_gain_cache[token] = float(gain)

        for scan in target_scan_set.scans:
            scan.gain = float(gain)
            scan.last_update = datetime.now(timezone.utc)

        obs.last_update = datetime.now(timezone.utc)
        cache_msg = f" and cached token {token}" if token is not None and token != "AUTO" else ""

        logger.info(f"Telescope Manager applied auto gain {float(gain)} dB to target config {obs.tgt_idx} " + \
                    f"for observation {obs.obs_id}{cache_msg}.")

    def process_sdp_connected(self, event) -> Action:
        """ Processes Science Data Processor connected events.
        """
        logger.info(f"Telescope Manager connected to Science Data Processor: {event.remote_addr}")

        self.telmodel.sdp.tm_connected = CommunicationStatus.ESTABLISHED
        self.telmodel.tel_mgr.sdp_connected = CommunicationStatus.ESTABLISHED

    def process_sdp_disconnected(self, event) -> Action:
        """ Processes Science Data Processor disconnected events.
        """
        logger.info(f"Telescope Manager disconnected from Science Data Processor: {event.remote_addr}")

        self.telmodel.sdp.tm_connected = CommunicationStatus.NOT_ESTABLISHED
        self.telmodel.tel_mgr.sdp_connected = CommunicationStatus.NOT_ESTABLISHED

        return self.abort_observations()

    def process_sdp_msg(self, event, api_msg: dict, api_call: dict, payload: bytearray) -> Action:
        """ Processes api messages received on the Science Data Processor service access point (SAP)
            API messages are already translated and validated before being passed to this method.
        """
        logger.info(f"Telescope Manager received Science Data Processor {api_call['msg_type']} msg, action code: {api_call['action_code']}, property: {api_call.get('property','')}")
        action = Action()

        dt = api_msg.get("timestamp")
        if dt is not None:
            # Stop the corresponding retry timers
            action.set_timer_action(Action.Timer(name=f"{self.telmodel.sdp.sdp_id}_req_timer_retry:{dt}", timer_action=Action.Timer.TIMER_STOP))
            action.set_timer_action(Action.Timer(name=f"{self.telmodel.sdp.sdp_id}_req_timer_final:{dt}", timer_action=Action.Timer.TIMER_STOP))

        # If the api call indicates that an error occured
        if api_call.get('status','') == dmd_protocol.STATUS_ERROR:
            message = f"Science Data Processor: {api_call.get('message') or 'Unspecified processing error.'}"
            logger.error(self.set_last_err(message))

            # If the status update message contains additional observation data, retrieve the related observation 
            obs_data = api_call.get('obs_data', None)
            obs_id = obs_data.get('obs_id', None) if obs_data is not None and isinstance(obs_data, dict) else None
            obs = self.telmodel.oda.obs_store.get_obs_by_id(obs_id) if obs_id is not None else None

            # If the related observation was identified, trigger the workflow to move to ABORT
            if obs is not None and obs.obs_state in ACTIVE_OBSERVATION_STATES:
                action.set_obs_transition(obs=obs, transition=ObsTransition.ABORT, error_message=message)
            elif obs is not None:
                logger.info('Ignoring Science Data Processor error for inactive observation %s (state %s).',
                            obs.obs_id, obs.obs_state.name)

        elif api_call.get('status','') != dmd_protocol.STATUS_ERROR:

            # If a status update is received, update the Science Data Processor Model 
            if api_call.get('property','') == dmd_protocol.PROPERTY_STATUS:
                self.telmodel.sdp = ScienceDataProcessorModel.from_dict(api_call['value'])

            elif api_call.get('property','') == tm_sdp.PROPERTY_SCAN_CONFIG:
                logger.info(f"Telescope Manager received Science Data Processor SCAN_CONFIG update: {api_call['value']}")

                dig_config = api_call['value']

                # Copy key value pairs from scan config rsp msg into SDP model digitiser store configuration for the related digitiser
                dig_id = dig_config.get('dig_id', None) if dig_config is not None and isinstance(dig_config, dict) else None
                dig = self.telmodel.sdp.dig_store.get_dig_by_id(dig_id) if dig_id is not None else None

                if dig is not None:
                    for key in dig_config.keys():
                        if key == tm_dig.PROPERTY_SCANNING and dig_config[key] is None:
                            continue  # Legacy partial updates used null to mean unchanged.
                        if key == "filter_bank":
                            filter_bank = dig_config[key]
                            if isinstance(filter_bank, dict):
                                filter_bank = FilterBank(**filter_bank)
                            dig.filter_bank = filter_bank
                        elif key in dig.schema.schema.keys():
                            setattr(dig, key, dig_config[key])
                        elif key == tm_sdp.PROPERTY_SPECTRAL_RESOLUTION:
                            dig.channels = int(dig_config[key])
                        elif key == "load":
                            load_value = dig_config[key].get("load") if isinstance(dig_config[key], dict) else dig_config[key]

                            if isinstance(load_value, bool):
                                dig.load_active = load_value
                    dig.last_update = datetime.now(timezone.utc)
                else:
                    message = f"Telescope Manager received Science Data Processor SCAN_CONFIG rsp for unknown digitiser {dig_id}\n{api_call}"
                    logger.warning(self.set_last_err(message))

            elif api_call.get('property','') == tm_sdp.PROPERTY_OBS_RESET:
                logger.info(f"Telescope Manager received Science Data Processor OBS_RESET response: {api_call['value']}")

            elif api_call.get('property','') == tm_sdp.PROPERTY_OBS_COMPLETE:
                logger.info(f"Telescope Manager received Science Data Processor OBS_COMPLETE response: {api_call['value']}")
                
                # Update SDP digitiser configuration for the relevant observation
                obs_id = api_call['value'].get('obs_id') if api_call['value'] is not None and isinstance(api_call['value'], dict) else None
                dig = self.telmodel.sdp.dig_store.get_dig_by_obs_id(obs_id) if obs_id is not None else None
                if dig is not None:
                    # Reset the scanning field of the digitiser
                    dig.scanning = False
                    dig.last_update = datetime.now(timezone.utc)

            # Else if a scan complete advice is received, process it 
            elif api_call.get('property','') == tm_sdp.PROPERTY_SCAN_COMPLETE:

                logger.info(f"Telescope Manager received Science Data Processor SCAN_COMPLETE update: {api_call['value']}")
                # Copy all key value pairs from the api_call scan complete msg into the Science Data Processor model
                completed_scan = ScanModel.from_dict(api_call['value'])

                obs_id = completed_scan.obs_id
                scan_id = completed_scan.scan_id

                obs = self.telmodel.oda.obs_store.get_obs_by_id(obs_id) if obs_id is not None else None
                scan = obs.get_target_scan_by_id(scan_id) if obs is not None else None

                # If we identified the observation that the scan belongs to, transition its workflow accordingly
                if obs is not None:
                    action.set_obs_transition(obs=obs, transition=ObsTransition.SCAN_COMPLETED)
                    
                    # If we identified the scan within the observation, update its metadata on disk
                    if scan is not None:
                        scan.update_from_model(completed_scan)
                        self._apply_target_pec_to_scan(obs, scan)
                        self._apply_weather_summary_to_scan(obs, scan)

                        filename = util.gen_file_prefix(
                            dt=completed_scan.read_start,
                            entity_id=completed_scan.dig_id,
                            gain=completed_scan.gain,
                            duration=completed_scan.duration,
                            sample_rate=completed_scan.sample_rate,
                            center_freq=completed_scan.center_freq,
                            spectral_resolution=completed_scan.spectral_resolution,
                            instance_id=scan.scan_id, 
                            scan_type=scan.scan_type,
                            filetype="meta") + ".json"

                        scan.save_to_disk(output_dir=self.telmodel.get_scan_store_dir(), filename=filename)

                        # Ask the Dish Manager for the two pointing samples
                        # nearest the scan's first and last digitiser reads.
                        # The scan id is echoed by DM so the response can be
                        # associated with this scan without another lookup by
                        # timestamp.
                        if (isinstance(completed_scan.read_start, datetime) and isinstance(completed_scan.read_end, datetime)):
                            pointing_req = self._construct_req_to_dm(
                                entity=obs.dsh_id,
                                property=tm_dm.PROPERTY_POINTING,
                                value=BaseModel._serialise([
                                    completed_scan.read_start,
                                    completed_scan.read_end,
                                ]),
                                message="",
                                action_code=dmd_protocol.ACTION_CODE_GET,
                            )
                            pointing_req.set_echo_data({"scan_id": scan_id})
                            action.set_msg_to_remote(pointing_req)
                            action.set_timer_action(Action.Timer(
                                name=f"{obs.dsh_id}_req_timer_retry:{pointing_req.get_timestamp()}",
                                timer_action=self._get_request_timeout_ms(pointing_req),
                                echo_data=pointing_req,
                            ))
                        else:
                            logger.warning("Telescope Manager cannot request pointing for scan %s because read_start or read_end is unavailable.", scan_id)

                    status, message = dmd_protocol.STATUS_SUCCESS, f"Telescope Manager processed SCAN_COMPLETE for observation {obs_id} scan {scan_id}"
                    logger.info(message)

                else:
                    # Respond with success even though the observation is not found, as a user may be performing a manual scan via the UI
                    status, message = dmd_protocol.STATUS_SUCCESS, f"Telescope Manager received SCAN_COMPLETE for user-initiated observation {obs_id} scan {scan_id}"
                    logger.info(message)

                sdp_rsp = self._construct_rsp_to_sdp(status, message, api_msg, api_call)
                action.set_msg_to_remote(sdp_rsp)

            # Else update an individual property if it exists in the Science Data Processor model
            elif api_call.get('property','') in self.telmodel.sdp.schema.schema:
                try:
                    setattr(self.telmodel.sdp, api_call.get('property',''), api_call['value'])
                except XSoftwareFailure as e:
                    logger.error(self.set_last_err(f"Telescope Manager error setting attribute {api_call.get('property','')} on Science Data Processor: {e}"))
                    return action
            else:
                message = f"Telescope Manager received unknown Science Data Processor property update: {api_call.get('property')}"
                logger.warning(self.set_last_err(message))
                return action

            # If the api call is a rsp message
            if api_call['msg_type'] == dmd_protocol.MSG_TYPE_RSP:
              
                # If the status update message contains additional observation data, extract the related observation 
                obs_data = api_call.get('obs_data', None)
                obs_id = obs_data.get('obs_id', None) if obs_data is not None and isinstance(obs_data, dict) else None
                obs = self.telmodel.oda.obs_store.get_obs_by_id(obs_id) if obs_id is not None else None

                # If the observation was identified and is in CONFIGURING state, trigger a review of the configuration updates
                if obs is not None:

                    config_mismatched = False

                    # Check for remaining mismatches between desired and current configuration properties
                    for config_key, new_value in obs_data.items():
                        if config_key in self.telmodel.sdp.schema.schema:
                            current_value = getattr(self.telmodel.sdp, config_key, None)
                            if current_value != new_value:
                                config_mismatched = True
                                break

                    # If no mismatches remain, the configuration update has been applied successfully
                    if not config_mismatched and obs.obs_state == ObsState.CONFIGURING:
                        logger.info(f"Telescope Manager configuration update for observation {obs_id} has been applied successfully by Science Data Processor.")
                        action.set_obs_transition(obs=obs, transition=ObsTransition.CONFIGURE_RESOURCES)

        # Update Telescope Model timestamp based on received SDP api_call
        self.telmodel.sdp.last_update = datetime.fromisoformat(dt) if dt else datetime.now(timezone.utc)
        return action

    def process_timer_event(self, event) -> Action:
        """ Processes timer events.
        """
        logger.debug(f"Telescope Manager timer event: {event}")

        action = Action()

        scheduler = getattr(self, 'schedule', None)
        if event.name == POLL_TIMER:
            if scheduler is not None and not getattr(event, 'timer_cancelled', False):
                return scheduler.reconcile(action)
            return action
        if event.name.startswith(DEADLINE_PREFIX):
            if scheduler is not None and not getattr(event, 'timer_cancelled', False):
                obs = event.user_ref
                if obs is not None and scheduler.clock() >= scheduler.admitted.get(obs.obs_id, datetime.max.replace(tzinfo=timezone.utc)):
                    return scheduler.deadline(obs, action)
            return action

        # Handle an initial request msg timer retry e.g. dig001_req_timer_retry:<timestamp> or sdp001_req_timer_retry:<timestamp>
        if "req_timer_retry" in event.name:
            
            logger.warning(f"Telescope Manager timed out waiting for response msg {event.name}, retrying request msg")

            # Resend the API request if the timer user_ref is set (containing the original request message)
            if event.user_ref is not None:

                req_msg: APIMessage = event.user_ref
                final_timer = re.sub(r':.*$', f':{req_msg.get_timestamp()}', event.name.replace("retry", "final"))

                action.set_msg_to_remote(req_msg)
                action.set_timer_action(Action.Timer(
                    name=final_timer, 
                    timer_action=self._get_request_timeout_ms(req_msg),
                    echo_data=req_msg))

        # Handle a final request msg timer e.g. dig002_req_timer_final:<timestamp> or sdp002_req_timer_final:<timestamp>
        elif "req_timer_final" in event.name:
            
            message = f"Telescope Manager timed out waiting for response msg {event.name} after final retry, aborting retries.\n{event}"
            logger.warning(self.set_last_err(message))

            if event.user_ref is not None:

                req_msg: APIMessage = event.user_ref
                echo = req_msg.get_echo_data()
                api_call = req_msg.get_api_call()
                obs_id = None

                pending_gains = getattr(self, "_pending_auto_gain_requests", {})
                if pending_gains.get(req_msg.get_entity()) == req_msg.get_timestamp():
                    pending_gains.pop(req_msg.get_entity())

                if echo is not None and isinstance(echo, dict):
                    new_config = echo["echo_data"] if "echo_data" in echo else echo
                    obs_id = new_config["obs_id"] if new_config is not None and "obs_id" in new_config else None

                if obs_id is None and api_call is not None and isinstance(api_call, dict):
                    obs_data = api_call.get("obs_data")
                    obs_id = obs_data.get("obs_id") if isinstance(obs_data, dict) else None

                obs = self.telmodel.oda.obs_store.get_obs_by_id(obs_id) if obs_id is not None else None

                # If the observation is still in CONFIGURING state, ABORT the observation
                if obs is not None and obs.obs_state == ObsState.CONFIGURING:
                    message = f"Telescope Manager aborting observation {obs_id} after request timeout for {event.name}."
                    logger.warning(self.set_last_err(message))
                    action.set_obs_transition(obs=obs, transition=ObsTransition.ABORT, error_message=message)

        # Handle observation start timer event
        elif event.name.startswith("obs_start_timer"):
            logger.info(f"Telescope Manager observation timer event: {event}")

            if not getattr(event, 'timer_cancelled', False):
                self.oet.start_next_obs_timer(action)

        # Handle observation configuring timeout timer event
        elif event.name.startswith("obs_configuring_timer"):
            logger.info(f"Telescope Manager observation configuring timer event: {event}")

            obs: ObsModel = event.user_ref if isinstance(event.user_ref, ObsModel) else None

            if obs is not None and obs.obs_state == ObsState.CONFIGURING:
                dsh_mgr = getattr(getattr(self, "telmodel", None), "dsh_mgr", None)
                dish = (dsh_mgr.get_dish_by_id(obs.dsh_id) if dsh_mgr is not None and obs.dsh_id is not None else None)

                estimated_tgt_acq_dt = dish.tgt_acq_dt if dish is not None else None
                if (isinstance(estimated_tgt_acq_dt, datetime) and estimated_tgt_acq_dt.tzinfo is None):
                    estimated_tgt_acq_dt = estimated_tgt_acq_dt.replace(tzinfo=timezone.utc)

                # The dish target-acquisition timestamp initially contains the
                # estimate returned by Dish Manager and is later replaced by the
                # actual acquisition time. Allow 30 seconds after arrival for
                # controller polling and the acquisition notification, even
                # when the estimate has just passed. Keep the deadline anchored
                # to arrival so repeated timer events cannot extend it forever.
                now = datetime.now(timezone.utc)
                acquisition_deadline = (
                    estimated_tgt_acq_dt + timedelta(seconds=30)
                    if isinstance(estimated_tgt_acq_dt, datetime) else None
                )
                if acquisition_deadline is not None and acquisition_deadline > now:
                    delta_ms = max(1, int((acquisition_deadline - now).total_seconds() * 1000))

                    message = f"Telescope Manager observation {obs.obs_id} configuration timeout occurred, but the target acquisition deadline" + \
                         f" ({acquisition_deadline}, arrival: {estimated_tgt_acq_dt} + 30 seconds)" + f" is in the future (delta: {delta_ms} ms)" + ", restarting observation configuring timer to wait for target acquisition."
                    
                    logger.info(message)
                    action.set_timer_action(Action.Timer(
                        name=f"obs_configuring_timer:{obs.obs_id}",
                        timer_action=delta_ms,
                        echo_data=obs))
                else:
                    message = f"Telescope Manager observation {obs.obs_id} configuration timeout occurred, aborting observation"
                    logger.warning(self.set_last_err(message))
                    action.set_obs_transition(obs=obs, transition=ObsTransition.ABORT, error_message=message)

        # Handle observation scanning timeout timer event
        elif event.name.startswith("obs_scanning_timer"):
            logger.info(f"Telescope Manager observation scanning timer event: {event}")

            obs: ObsModel = event.user_ref if isinstance(event.user_ref, ObsModel) else None

            if obs is not None and obs.obs_state == ObsState.SCANNING:
                message = f"Telescope Manager observation {obs.obs_id} scanning timeout occurred, ending scan"
                logger.warning(self.set_last_err(message))
                action.set_obs_transition(obs=obs, transition=ObsTransition.SCAN_ENDED)

        # Handle observation aborting timeout timer event
        elif event.name.startswith("obs_abort_timer"):
            logger.info(f"Telescope Manager observation abort timer fired: {event.name}")

            obs: ObsModel = event.user_ref if isinstance(event.user_ref, ObsModel) else None

            if obs is not None and obs.obs_state == ObsState.ABORTED:
                message = f"Telescope Manager observation {obs.obs_id} abort timeout occurred, releasing resources"
                logger.warning(self.set_last_err(message))
                action.set_obs_transition(obs=obs, transition=ObsTransition.RELEASE_RESOURCES)

        return action

    def update_sdp_configuration(self, old_config, new_config, action):
        """ Constructs and sends property set requests to the Science Data Processor.
            Only properties that changed values are sent.
            Parameters:
                old_config: dict of previous configuration values
                new_config: dict of desired configuration values
                action: Action object to append messages and timers to
            Returns updated Action object.
        """

        if self.telmodel.tel_mgr.sdp_connected != CommunicationStatus.ESTABLISHED:
            message = f"Telescope Manager cannot send Science Data Processor configuration update, not connected\n{new_config}"
            logger.warning(self.set_last_err(message))
            return action

        # Extract sdp_id from the incoming SDP configuration event (JSON)
        sdp_id = new_config.get("sdp_id", None)

        for config_key in new_config.keys():
            config_value = new_config[config_key]

            # If key value is unchanged, skip it
            if old_config and config_key in old_config and old_config[config_key] == config_value:
                continue

            logger.info(f"Science Data Processor configuration update for key: {config_key}, value: {config_value}")

            property = value = None
            (property, value) = map.get_property_name_value(config_key, config_value)

            if property is None:
                if config_key not in ["obs_id", "sdp_id"]: # obs_id and sdp_id are used for internal tracking
                    logger.warning(f"Telescope Manager ignoring science data processor configuration item: {config_key}")
                continue
        
            sdp_req = self._construct_req_to_sdp(property=property, value=value, message="")
            
            # Attach all new configuration to the request for tracking
            api_call = sdp_req.get_api_call()
            api_call['obs_data'] = new_config.copy() # Shallow copy

            action.set_msg_to_remote(sdp_req)
            action.set_timer_action(Action.Timer(
                name=f"{sdp_id}_req_timer_retry:{sdp_req.get_timestamp()}", 
                timer_action=self.telmodel.tel_mgr.app.msg_timeout_ms, 
                echo_data=sdp_req))
                
        return action

    def update_dig_configuration(self, old_config, new_config, action):
        """ Constructs and sends property set requests to the Digitiser.
            Only properties that changed values are sent.
            Parameters:
                old_config: dict of previous configuration values
                new_config: dict of desired configuration values
                action: Action object to append messages and timers to
            Returns updated Action object.
        """

        # Extract dig_id from the incoming DIG configuration event (JSON)
        dig_id = new_config.get("dig_id", None)
        digitiser = self.telmodel.dig_store.get_dig_by_id(dig_id) if dig_id is not None else None

        if digitiser is not None and digitiser.tm_connected != CommunicationStatus.ESTABLISHED:
            message = f"Telescope Manager cannot send Digitiser {dig_id} configuration update, not connected\n{new_config}"
            logger.warning(self.set_last_err(message))
            return action

        for config_key in new_config.keys():
            config_value = new_config[config_key]

            # If key value is unchanged, skip it
            if old_config and config_key in old_config and old_config[config_key] == config_value:
                continue

            logger.info(f"Digitiser configuration update for key: {config_key}, value: {config_value}")

            property = method = value = None

            method, method_value = map.get_method_name_value(config_key, config_value)

            if method is None:
                property, value = map.get_property_name_value(config_key, config_value)
            else:
                property, value = None, method_value

            if method is None and property is None:
                if config_key not in ["obs_id", "dig_id"]: # obs_id and dig_id are used for internal tracking
                    logger.warning(f"Telescope Manager ignoring digitiser configuration item: {config_key}")
                continue

            if method is None and property is not None and value is None:
                logger.warning(f"Telescope Manager ignoring digitiser configuration item with invalid value: {config_key}={config_value}")
                continue
        
            dig_req = self._construct_req_to_dig(entity=dig_id, property=property, method=method, value=value, message="")

            # Attach all new configuration to the request for tracking
            api_call = dig_req.get_api_call()
            api_call['obs_data'] = BaseModel._serialise(new_config.copy()) # Shallow copy

            action.set_msg_to_remote(dig_req)
            action.set_timer_action(Action.Timer(
                name=f"{dig_id}_req_timer_retry:{dig_req.get_timestamp()}", 
                timer_action=self._get_request_timeout_ms(dig_req), 
                echo_data=dig_req))
                
        return action

    def update_dsh_configuration(self, old_config, new_config, action):
        """ Constructs and sends property set requests to the Dish Manager.
            Only properties that changed values are sent.
            Parameters:
                old_config: dict of previous configuration values
                new_config: dict of desired configuration values
                action: Action object to append messages and timers to
            Returns updated Action object.
        """

        if self.telmodel.tel_mgr.dm_connected != CommunicationStatus.ESTABLISHED:
            message = f"Telescope Manager cannot send Dish Manager configuration update, not connected\n{new_config}"
            logger.warning(self.set_last_err(message))
            return action

        # Extract dsh_id from the incoming DM configuration event (JSON)
        dsh_id = new_config.get("dsh_id", None)

        for config_key in new_config.keys():
            config_value = new_config[config_key]

            # If key value is unchanged, skip it
            if old_config and config_key in old_config and old_config[config_key] == config_value:
                logger.info(f"Telescope Manager skipping unchanged Dish Manager configuration item: {config_key}, value: {config_value}")
                continue

            logger.info(f"Dish Manager configuration update for dish {dsh_id} key: {config_key}, value: {config_value}")

            property = value = None
            (property, value) = map.get_property_name_value(config_key, config_value)

            if property is None:
                if config_key not in ["obs_id", "dsh_id"]: # obs_id and dsh_id are used for internal tracking
                    logger.warning(f"Telescope Manager ignoring dish configuration item: {config_key}")
                continue
        
            dm_req = self._construct_req_to_dm(entity=dsh_id, property=property, value=value, message="")

            # Attach all new configuration to the request for tracking
            api_call = dm_req.get_api_call()
            api_call['obs_data'] = new_config.copy() # Shallow copy

            action.set_msg_to_remote(dm_req)
            action.set_timer_action(Action.Timer(
                name=f"{dsh_id}_req_timer_retry:{dm_req.get_timestamp()}", 
                timer_action=self.telmodel.tel_mgr.app.msg_timeout_ms, 
                echo_data=dm_req))
                
        return action

    def get_health_state(self) -> HealthState:
        """ Returns the current health state of this application.
        """
        if self.telmodel.tel_mgr.sdp_connected != CommunicationStatus.ESTABLISHED:
            message = "Telescope Manager health status set to DEGRADED: Science Data Processor not connected"
            self.set_last_err(message)
            return HealthState.DEGRADED

        elif self.telmodel.tel_mgr.dm_connected != CommunicationStatus.ESTABLISHED:
            message = "Telescope Manager health status set to DEGRADED: Dish Manager not connected"
            self.set_last_err(message)
            return HealthState.DEGRADED

        else:
            return HealthState.OK

    def process_status_event(self, event) -> Action:
        """ Processes status update events. 
            Calls get_app_processor_state() to update the Telescope Model status.
            Reads the scan store directory to update the scan store file lists.
        """
        status = self.get_app_processor_state()

        scan_store_dir = self.telmodel.sdp.app.arguments.get('scan_store_dir','~/') if self.telmodel.sdp.app.arguments is not None else '~/'
        scan_store_dir = os.path.expanduser(scan_store_dir)

        if Path(scan_store_dir).exists():

            logger.info(f"Telescope Manager reading scan store directory: {scan_store_dir}")    

            # Read scan store directory listing
            spr_files = list(Path(scan_store_dir).glob("*spr.csv"))
            load_files = list(Path(scan_store_dir).glob("*load.csv"))
            tsys_files = list(Path(scan_store_dir).glob("*tsys.csv"))
            gain_files = list(Path(scan_store_dir).glob("*gain.csv"))
            meta_files = list(Path(scan_store_dir).glob("*meta.json"))

            # Sort by creation date in reverse order (newest first)
            spr_files.sort(key=lambda x: x.stat().st_ctime, reverse=True)
            load_files.sort(key=lambda x: x.stat().st_ctime, reverse=True)
            tsys_files.sort(key=lambda x: x.stat().st_ctime, reverse=True)
            gain_files.sort(key=lambda x: x.stat().st_ctime, reverse=True)
            meta_files.sort(key=lambda x: x.stat().st_ctime, reverse=True)

            # Limit to the latest 10 files of each type
            spr_files = spr_files[:10]
            load_files = load_files[:10]
            tsys_files = tsys_files[:10]
            gain_files = gain_files[:10]
            meta_files = meta_files[:10]

            # Combine into a single list of scan files
            scan_files = spr_files + load_files + tsys_files + gain_files + meta_files

            self.telmodel.oda.scan_store.spr_files = []
            self.telmodel.oda.scan_store.load_files = []
            self.telmodel.oda.scan_store.tsys_files = []
            self.telmodel.oda.scan_store.gain_files = []
            self.telmodel.oda.scan_store.meta_files = []

            for scan_file in scan_files:
                if scan_file.name.endswith("spr.csv"):
                    self.telmodel.oda.scan_store.spr_files.append(scan_file.name)
                elif scan_file.name.endswith("load.csv"):
                    self.telmodel.oda.scan_store.load_files.append(scan_file.name)
                elif scan_file.name.endswith("tsys.csv"):
                    self.telmodel.oda.scan_store.tsys_files.append(scan_file.name)
                elif scan_file.name.endswith("gain.csv"):
                    self.telmodel.oda.scan_store.gain_files.append(scan_file.name)
                elif scan_file.name.endswith("meta.json"):
                    self.telmodel.oda.scan_store.meta_files.append(scan_file.name)

            self.telmodel.oda.scan_store.last_update = datetime.now(timezone.utc)
            self.telmodel.oda.last_update = datetime.now(timezone.utc)

        self.telmodel.tel_mgr.last_update = datetime.now(timezone.utc)

    def _apply_target_pec_to_scan(self, obs, scan: ScanModel):
        """Copy the latest target-level PEC from the DM snapshot onto a completed scan."""
        if obs is None or scan is None:
            return

        dsh_mgr = self.telmodel.dsh_mgr
        dsh_model = dsh_mgr.get_dish_by_id(obs.dsh_id) if dsh_mgr is not None and obs.dsh_id is not None else None

        if dsh_model is None:
            logger.debug(f"Telescope Manager could not find dish {obs.dsh_id} to attach PEC to scan {scan.scan_id}.")
            return

        tgt_idx = scan.tgt_idx
        tgt_id = f"{obs.obs_id}-{tgt_idx}" if obs.obs_id is not None and tgt_idx is not None else None
        tgt_pec = dsh_model.get_pec_by_tgt_id(tgt_id) if tgt_id is not None else None

        if tgt_pec is None:
            logger.debug(f"Telescope Manager could not find target PEC {tgt_id} for scan {scan.scan_id}.")
            return

        scan.tgt_alt_pec_rms = float(tgt_pec.alt_rms)
        scan.tgt_az_pec_rms = float(tgt_pec.az_rms)
        scan.tgt_pec_last_update = tgt_pec.last_update

    @staticmethod
    def _normalise_scan_pointing_ref(point) -> dict | None:
        """Validate and normalise one Dish Manager pointing response record."""
        if not isinstance(point, dict):
            return None

        pointing_altaz = point.get("pointing_altaz")
        if not isinstance(pointing_altaz, dict):
            return None
        alt = pointing_altaz.get("alt")
        az = pointing_altaz.get("az")
        if not isinstance(alt, (int, float)) or not isinstance(az, (int, float)):
            return None

        offsets = {}
        for name, low, high in (("pointing_offset", -180.0, 180.0),
                                ("pointing_position_angle", 0.0, 360.0)):
            value = point.get(name)
            if value is not None and (not isinstance(value, (int, float)) or not low <= value <= high):
                return None
            offsets[name] = float(value) if value is not None else None

        def parse_datetime(value) -> datetime | None:
            if isinstance(value, dict) and value.get("_type") == "datetime":
                value = value.get("value")
            if isinstance(value, datetime):
                parsed = value
            elif isinstance(value, str):
                try:
                    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    return None
            else:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)

        recorded_datetime = parse_datetime(point.get("datetime"))
        if recorded_datetime is None:
            return None

        return {
            "datetime": recorded_datetime,
            "pointing_altaz": {"alt": float(alt), "az": float(az)},
            **offsets,
        }

    def _save_scan_metadata(self, scan: ScanModel) -> None:
        """Write the current scan model to its standard metadata file."""
        filename = util.gen_file_prefix(
            dt=scan.read_start,
            entity_id=scan.dig_id,
            gain=scan.gain,
            duration=scan.duration,
            sample_rate=scan.sample_rate,
            center_freq=scan.center_freq,
            spectral_resolution=scan.spectral_resolution,
            instance_id=scan.scan_id,
            scan_type=scan.scan_type,
            filetype="meta",
        ) + ".json"
        scan.save_to_disk(
            output_dir=self.telmodel.get_scan_store_dir(),
            filename=filename,
        )

    def _select_weather_summary_for_dish(self, dsh_model) -> WeatherSummary:
        """Select the most appropriate weather summary for a dish."""
        weather_store = self.telmodel.dsh_mgr.weather_store if self.telmodel.dsh_mgr is not None else None
        summaries = weather_store.weather_summaries if weather_store is not None else []

        if not summaries:
            return None

        if dsh_model.ws_id is not None:
            summary = weather_store.get_summary_by_ws_id(dsh_model.ws_id)
            if summary is not None:
                return summary

        if len(summaries) == 1:
            return summaries[0]

        nearest_summary = None
        nearest_distance = float("inf")

        for summary in summaries:
            station = weather_store.get_station(summary.ws_id)
            if station is None or station.latitude is None or station.longitude is None:
                continue

            distance = (station.latitude - dsh_model.latitude) ** 2 + (station.longitude - dsh_model.longitude) ** 2
            if distance < nearest_distance:
                nearest_distance = distance
                nearest_summary = summary

        return nearest_summary if nearest_summary is not None else summaries[0]

    def _apply_weather_summary_to_scan(self, obs, scan: ScanModel):
        """Copy the latest rolling weather summary from the DM snapshot onto a completed scan."""
        if obs is None or scan is None:
            return

        dsh_mgr = self.telmodel.dsh_mgr
        dsh_model = dsh_mgr.get_dish_by_id(obs.dsh_id) if dsh_mgr is not None and obs.dsh_id is not None else None

        if dsh_model is None:
            logger.debug(f"Telescope Manager could not find dish {obs.dsh_id} to attach weather metadata to scan {scan.scan_id}.")
            return

        summary = self._select_weather_summary_for_dish(dsh_model)
        if summary is None:
            logger.debug(f"Telescope Manager could not find a weather summary for dish {dsh_model.dsh_id} and scan {scan.scan_id}.")
            return
        if summary.sample_count == 0 or summary.last_sample_time is None:
            logger.debug(f"Telescope Manager found no fresh weather samples for dish {dsh_model.dsh_id} and scan {scan.scan_id}.")
            return

        scan.ws_id = summary.ws_id
        scan.ws_sec = summary.sample_secs
        scan.wind_avg = float(summary.wind_avg)
        scan.wind_rms = float(summary.wind_rms)
        scan.wind_max = float(summary.wind_max)
        scan.wind_sample_count = summary.sample_count
        scan.wind_sample_time = summary.last_sample_time

    def _construct_req_to_dig(self, entity=None, property=None, method=None, value=None, message=None) -> APIMessage:
        """ Constructs a request message to the Digitiser.
        """

        dig_req = APIMessage(api_version=self.dig_api.get_api_version())

        # If property is auto gain or read_samples
        if method is not None:
            dig_req.set_json_api_header(
                api_version=self.dig_api.get_api_version(), 
                dt=datetime.now(timezone.utc), 
                from_system=self.app_model.app_name, 
                to_system="dig", 
                entity=entity if entity else "<undefined>",
                api_call={
                    "msg_type": "req", 
                    "action_code": "method", 
                    "method": method, 
                    "params": value if value is not None else {}
            })
        elif property is not None:
            dig_req.set_json_api_header(
                api_version=self.dig_api.get_api_version(), 
                dt=datetime.now(timezone.utc), 
                from_system=self.app_model.app_name, 
                to_system="dig", 
                entity=entity if entity else "<undefined>",
                api_call={
                    "msg_type": "req", 
                    "action_code": "set", 
                    "property": property, 
                    "value": value if value is not None else 0, 
                    "message": message if message else ""
            })

        if method in [tm_dig.METHOD_GET_AUTO_GAIN, tm_dig.METHOD_SET_AUTO_GAIN]:
            if not hasattr(self, "_pending_auto_gain_requests"):
                self._pending_auto_gain_requests = {}
            self._pending_auto_gain_requests[entity] = dig_req.get_timestamp()

        return dig_req

    def _get_request_timeout_ms(self, req_msg: APIMessage) -> int:
        """Return a request timeout tailored to the API call being sent."""
        timeout_ms = self.telmodel.tel_mgr.app.msg_timeout_ms
        api_call = req_msg.get_api_call() if req_msg is not None else {}

        if (
            isinstance(api_call, dict)
            and api_call.get("action_code") == tm_dig.ACTION_CODE_METHOD
            and api_call.get("method") in [tm_dig.METHOD_GET_AUTO_GAIN, tm_dig.METHOD_SET_AUTO_GAIN]
        ):
            return max(timeout_ms, self.AUTO_GAIN_TIMEOUT_MS)

        return timeout_ms

    def _construct_req_to_sdp(self, property=None, value=None, message=None) -> APIMessage:
        """ Constructs a request message to the Science Data Processor.
        """

        sdp_req = APIMessage(api_version=self.sdp_api.get_api_version())

        if property is not None:
            sdp_req.set_json_api_header(
                api_version=self.sdp_api.get_api_version(), 
                dt=datetime.now(timezone.utc), 
                from_system=self.app_model.app_name, 
                to_system="sdp", 
                api_call={
                    "msg_type": "req", 
                    "action_code": "set", 
                    "property": property, 
                    "value": value if value is not None else 0, 
                    "message": message if message else ""
            })

        return sdp_req

    def _construct_req_to_dm(self, entity=None, property=None, value=None, message=None, action_code=dmd_protocol.ACTION_CODE_SET) -> APIMessage:
        """ Constructs a request message to the Dish Manager.
        """

        dm_req = APIMessage(api_version=self.dm_api.get_api_version())
        if property is not None:
            dm_req.set_json_api_header(
                api_version=self.dm_api.get_api_version(), 
                dt=datetime.now(timezone.utc), 
                from_system=self.app_model.app_name, 
                to_system="dm",
                entity=entity if entity else "<undefined>",
                api_call={
                    "msg_type": "req", 
                    "action_code": action_code,
                    "property": property, 
                    "value": value if value is not None else 0, 
                    "message": message if message else ""
            })

        return dm_req

    def _construct_rsp_to_sdp(self, status, message, api_msg: dict, api_call: dict) -> APIMessage:
        """ Constructs a response message to the Science Data Processor.
        """
        # Prepare rsp msg to sdp containing result of an api call
        sdp_rsp = APIMessage(api_msg=api_msg, api_version=self.sdp_api.get_api_version())
        sdp_rsp.switch_from_to()
        sdp_rsp_api_call = {
            "msg_type": "rsp", 
            "action_code": api_call['action_code'], 
            "status": status, 
        }
        if api_call.get('property') is not None:
            sdp_rsp_api_call["property"] = api_call['property']

        if api_call.get('value') is not None:
            sdp_rsp_api_call["value"] = api_call['value']

        if message is not None:
            sdp_rsp_api_call["message"] = message

        sdp_rsp.set_api_call(sdp_rsp_api_call)  
        return sdp_rsp

    def abort_observations(self, dig_id: str = None, dsh_id: str=None, action=None) -> Action:
        """ Aborts ongoing observations matching the given digitiser ID or dish manager ID.
            If both IDs are None, aborts all ongoing observations.
            Returns an Action object containing the observation abort transition
        """
        action = Action() if action is None else action

        dish1 = self.telmodel.dsh_mgr.get_dish_by_id(dsh_id) if dsh_id is not None else None
        dish2 = self.telmodel.dsh_mgr.get_dish_by_dig_id(dig_id) if dig_id is not None else None

        ids = []
        if dish1 is not None:
            ids.append(dish1.dsh_id)
        if dish2 is not None and dish2.dsh_id not in ids:
            ids.append(dish2.dsh_id)

        for obs in self.telmodel.oda.obs_store.obs_list:

            logger.debug(f"Checking whether to abort observation {obs.obs_id} in state {obs.obs_state.name} for dish manager ID {obs.dsh_id} and digitiser ID {dig_id} with filter dish manager IDs {ids} and filter digitiser ID {dig_id}")

            if obs.obs_state in [ObsState.CONFIGURING, ObsState.READY, ObsState.SCANNING]:

                if obs.dsh_id in ids or (dig_id is None and dsh_id is None):
                    
                    dish = self.telmodel.dsh_mgr.get_dish_by_id(obs.dsh_id)
                    dig = dish.dig_id if dish is not None else None

                    message = (f"Telescope Manager aborting observation {obs.obs_id}.\nConnection status:\n" + \
                        f"- Dish Manager {obs.dsh_id}: {self.telmodel.dsh_mgr.tm_connected.name}\n" + \
                        f"- Digitiser {dig}: {self.telmodel.dig_store.get_dig_by_id(dig).tm_connected.name if dig is not None else 'N/A'}\n" + \
                        f"- Science Data Processor: {self.telmodel.sdp.tm_connected.name}")
                    logger.info(message)
                    action.set_obs_transition(obs=obs, transition=ObsTransition.ABORT, error_message=message)

        return action


def main():
    tm = TelescopeManager()
    with tm.running(), ExitStack() as cleanup:
        # Web API inputs remain available in headless mode.
        # Share the live model; API handlers read current submodels per request.
        web_api = WebAPIHandler(
            event_queue=tm.get_queue(), host='127.0.0.1', port=5001,
            threads=tm.get_args().web_api_threads,
            telmodel=tm.telmodel,
        )
        cleanup.callback(web_api.stop)
        cleanup.callback(tm.close_ui_drivers)
        web_api.start()
        logger.info("Web API handler initialized and running on port 5001")

        if tm.is_headless():
            logger.info("Telescope Manager running in headless mode; skipping ui initialization and updates.")
            tm.wait_for_stop()
            return

        while not tm.stop_requested:
            tm._poll_ui_drivers()
            tm.wait_for_stop(1)


if __name__ == "__main__":
    main()
