import astropy.units as u
from astropy.coordinates import get_body
from astropy.coordinates import SkyCoord, EarthLocation, AltAz
from astropy.time import Time
from datetime import datetime, timezone, timedelta
from functools import partial
import logging
from logging.handlers import TimedRotatingFileHandler
import os
from pathlib import Path
import pytest
from queue import Queue
import time
import threading
from typing import Any

from api import protocol as dmd_protocol
from api import tm_dm, ws_dm
from dsh.drivers.driver import DishDriver
from dsh.drivers.drift.drift_driver import DriftDriver
from dsh.drivers.md01.md01_driver import MD01Driver
from dsh.drivers.motion.motion_driver import MotionDriver
from sdk.env.app import App
from sdk.ipc.message import APIMessage
from sdk.ipc.action import Action
from sdk.util.convert import parse_start_utc
from sdk.ipc.message import AppMessage
from sdk.ipc.tcp_client import TCPClient
from sdk.ipc.tcp_server import TCPServer
from sdk.models.comms import CommunicationStatus, InterfaceType
from sdk.models.dsh import DishManagerModel, DriverType, PointingState, DishMode, Capability
from sdk.models.health import HealthState
from sdk.models.oda import ObsList, ScanStore
from sdk.models.target import TargetModel, PointingType
from sdk.models.ws import WeatherData, WeatherStationList
from sdk.util.alarm_rsp_efficiency import get_alarm_rsp_efficiency
from sdk.util import log
from sdk.util.format import fmt_pointing_value
from sdk.util.registry import DISH_DRIVER_NAMESPACE, resolve
from sdk.util.xbase import XBase, XStreamUnableToExtract, XSoftwareFailure, XInvalidTransition
from web.dish_store import DishProfileStore

logger = logging.getLogger("dsh.dm")

SIDEREAL_RATE_DEG_PER_SEC = 360.0 / 86164.1  # Sidereal rate in degrees per second (86164.1 seconds in a sidereal day)

# Dish Manager (DM)

class DM(App):
    """A class representing the Dish Manager."""

    dm_model = DishManagerModel(id="dm001")

    def __init__(self, app_name: str = "dm"):

        super().__init__(app_name=app_name, app_model = self.dm_model.app)
        self.register_command_handler("stop", self.process_stop_command)

        # Telescope Manager interface
        self.tm_system = "tm"
        self.tm_api = tm_dm.TM_DM()
        # Telescope Manager TCP Server
        self.tm_endpoint = TCPServer(description=self.tm_system, queue=self.get_queue(), host=self.get_args().tm_host, port=self.get_args().tm_port)
        # Register Telescope Manager interface with the App
        self.register_interface(self.tm_system, self.tm_api, self.tm_endpoint, InterfaceType.APP_APP)
        # Set initial Telescope Manager connection status
        self.dm_model.tm_connected = CommunicationStatus.NOT_ESTABLISHED

        # Weather Station TCP Server
        self.ws_system = "ws"
        self.ws_api = ws_dm.WS_DM()
        self.ws_endpoint = TCPServer(description=self.ws_system, queue=self.get_queue(), host=self.get_args().ws_host, port=self.get_args().ws_port)
        # Register Weather Station interface with the App
        self.register_interface(self.ws_system, self.ws_api, self.ws_endpoint, InterfaceType.APP_APP)
        self.alarm_triggered = False # Flag to track whether a weather alarm is currently triggered based on Weather Station data and thresholds. 

        # Interfaces to each respective dish need to be managed by the respective dish drivers
        self.dish_drivers = {}        # Dictionary to hold a dish driver for each dish
        self.dish_locks = {}          # Dictionary of threading locks, one per dish
        self.dish_displays = {}       # Dictionary to hold DishDisplay objects for each dish
        self.weather_displays = {}    # Dictionary to hold WeatherDisplay objects for each weather station
        self.alarm_logger = self.get_alarm_logger()
        self.pointing_logger = self.get_pointing_logger()
        self.last_alarm_metrics_refresh_hour = None

    def _create_dish_display(self, dish_driver: DishDriver):
        """Create a dish display lazily so headless runs do not import Matplotlib."""
        from dsh.dish_display import DishDisplay

        return DishDisplay(driver=dish_driver)

    def _create_weather_display(self, ws_id: str):
        """Create a weather display lazily so headless runs do not import Matplotlib."""
        from dsh.weather_display import WeatherDisplay

        return WeatherDisplay(weather_store=self.dm_model.weather_store, ws_id=ws_id)

    def _get_dish_display(self, dish_id: str, dish_driver: DishDriver):
        """Return a display bound to the current driver, replacing stale displays."""
        display = self.dish_displays.get(dish_id)
        if display is None or display.driver is not dish_driver:
            if display is not None:
                logger.info(
                    "Dish Manager replacing stale DishDisplay for dish %s",
                    dish_id,
                )
                display.set_is_active(False)
                display._close_figure()
            else:
                logger.info("Dish Manager creating new DishDisplay for dish %s", dish_id)

            display = self._create_dish_display(dish_driver=dish_driver)
            self.dish_displays[dish_id] = display

        return display

    def _get_weather_display(self, ws_id: str):
        """Return a display bound to the current weather store, replacing stale displays."""
        weather_store = self.dm_model.weather_store
        display = self.weather_displays.get(ws_id)
        if display is None or display.weather_store is not weather_store:
            if display is not None:
                logger.info(
                    "Dish Manager replacing stale WeatherDisplay for weather station %s",
                    ws_id,
                )
                display.set_is_active(False)
                display._close_figure()
            else:
                logger.info(
                    "Dish Manager creating new WeatherDisplay for weather station %s",
                    ws_id,
                )

            display = self._create_weather_display(ws_id=ws_id)
            self.weather_displays[ws_id] = display

        return display

    def add_args(self, arg_parser): 
        """ Specifies the Dish Manager's command line arguments.
        """
        super().add_args(arg_parser)

        arg_parser.add_argument("--tm_host", type=str, required=False, help="TCP host to listen on for Telescope Manager commands", default="localhost")
        arg_parser.add_argument("--tm_port", type=int, required=False, help="TCP port for Telescope Manager commands", default=50002)
        arg_parser.add_argument("--ws_host", type=str, required=False, help="TCP host to listen on for Weather Station commands", default="localhost")
        arg_parser.add_argument("--ws_port", type=int, required=False, help="TCP port for Weather Station commands", default=51000)

    def _get_dish_lock(self, dsh_id: str) -> threading.RLock:
        """Get or create a threading lock for a specific dish."""
        if dsh_id not in self.dish_locks:
            self.dish_locks[dsh_id] = threading.RLock()
        return self.dish_locks[dsh_id]

    def _load_weather_station_config(self, input_dir: str, filename: str) -> WeatherStationList:
        """Load Weather Station configuration from disk."""

        try:
            weatherstation_store = self.dm_model.weather_store.load_from_disk(input_dir=input_dir, filename=filename)
        except FileNotFoundError:
            weatherstation_store = None

            message = f"Dish Manager could not load Weather Station configuration from directory {input_dir} file {filename}: File not found"
            logger.warning(self.set_last_err(message))

        if weatherstation_store is not None:
            logger.info(f"Dish Manager loaded {len(weatherstation_store.weather_stations)} weather station configurations from directory {input_dir} file {filename}")

        return weatherstation_store

    def _load_dish_config(self, input_dir: str, filename: str) -> DishManagerModel:
        """Load Dish configuration from disk."""

        try:
            dish_store = self.dm_model.dish_store.load_from_disk(input_dir=input_dir, filename=filename)
        except FileNotFoundError:
            dish_store = None

            message = f"Dish Manager could not load Dish configuration from directory {input_dir} file {filename}: File not found"
            logger.warning(self.set_last_err(message))

        if dish_store is not None and dish_store.dish_list is not None and len(dish_store.dish_list) == 0:
            message = f"Dish Manager did not find any configured dishes in directory {input_dir} file {filename}"
            logger.error(self.set_last_err(message))
        else:
            logger.info(f"Dish Manager loaded {len(dish_store.dish_list)} dish configurations from directory {input_dir} file {filename}")

        return dish_store

    def _instantiate_dish_driver(self, dish) -> DishDriver:
        """Instantiate a dish driver for a specific dish based on its driver type or custom driver reference."""

        driver_ref = None
        if dish.driver_config is not None:
            try:
                driver_ref = getattr(dish.driver_config, "driver", None) or getattr(dish.driver_config, "name", None)
            except XSoftwareFailure:
                driver_ref = None

        driver = None

        if driver_ref:
            ctor = resolve(DISH_DRIVER_NAMESPACE, driver_ref)
            if ctor is None:
                message = f"Dish Manager could not resolve custom driver '{driver_ref}' for Dish {dish.dsh_id}"
                logger.warning(self.set_last_err(message))
            else:
                try:
                    driver = ctor(dsh_model=dish)
                except TypeError:
                    driver = ctor(dish)
                logger.info("Dish Manager instantiated custom driver '%s' for Dish %s", driver_ref, dish.dsh_id)

        if driver is None:
            driver_type = dish.driver_type.name
            if driver_type == DriverType.MD01.name:
                driver = MD01Driver(dsh_model=dish)
                logger.info(f"Dish Manager instantiated MD01 driver for Dish {dish.dsh_id}")
            elif driver_type == DriverType.DRIFT.name:
                driver = DriftDriver(dsh_model=dish)
                logger.info(f"Dish Manager instantiated Drift driver for Dish {dish.dsh_id}")
            elif driver_type == DriverType.MOTION.name:
                driver = MotionDriver(dsh_model=dish, profile=self.get_args().profile)
                logger.info(f"Dish Manager instantiated Motion driver for Dish {dish.dsh_id}")
            else:
                message = f"Dish Manager cannot instantiate driver for Dish {dish.dsh_id} with unknown driver type {driver_type}"
                logger.warning(self.set_last_err(message))

        return driver

    def process_init(self) -> Action:
        """ Processes initialisation event on startup once all app processors are running.
            Runs in single threaded mode and switches to multi-threading mode after this method completes.
        """
        logger.debug(f"Dish Manager initialisation event")

        action = self.process_resync()

        # Start server endpoints and connect client endpoints to interfaces
        self.tm_endpoint.start()
        self.ws_endpoint.start()

        return action

    def process_resync(self) -> Action:
        """ Processes resync events to reload configuration from disk.
        """
        logger.info(f"Dish Manager resync configuration")

        action = Action()

        # Check if all dishes are in STOW, MAINTENANCE or SHUTDOWN mode before allowing resync to proceed
        for dish in self.dm_model.dish_store.dish_list:
            driver = self.dish_drivers.get(dish.dsh_id, None)
            if driver is None:
                continue  # Skip dishes without a driver
            if driver.get_capability() not in [Capability.OPERATE_FULL, Capability.OPERATE_DEGRADED]:
                continue  # Skip dishes without operational capability
            if driver.get_mode() not in [DishMode.STOW, DishMode.MAINTENANCE, DishMode.SHUTDOWN]:
                message = f"Dish Manager cannot resync configuration because Dish {dish.dsh_id} has OPERATIONAL capability and is not in STOW, MAINTENANCE, or SHUTDOWN (current mode: {driver.get_mode().name})"
                logger.error(self.set_last_err(message))
                raise XInvalidTransition(message)

        input_dir = f"./config/{self.get_args().profile}"

        # Load Weather Station configuration from disk, initialises wind and precipitation thresholds for the WeatherStationList model
        filename = "WeatherStationList.json"
        self.dm_model.weather_store = self._load_weather_station_config(input_dir=input_dir, filename=filename)
        self.dm_model.weather_store = self.dm_model.weather_store if self.dm_model.weather_store is not None else WeatherStationList()

        # Reset runtime alarm timing so the startup grace period is measured from the current time, not from a persisted config timestamp.
        self.dm_model.weather_store.created_dt = datetime.now(timezone.utc)
        self.dm_model.weather_store.trigger_dt = None
        self.dm_model.weather_store.weather_summaries = self.dm_model.weather_store.get_weather_summaries()

        # Load Dish configuration from disk, config file is located in ./config/<profile>/<model>.json
        # <profile> can be specified as a cmd line argument (provided by the App base class) default='default'
        # Config file defines initial list of dishes to be processed by the DM and their initial parameters such as driver type and location
        filename = "DishList.json"
        self.dm_model.dish_store = self._load_dish_config(input_dir=input_dir, filename=filename)
        capability_store = DishProfileStore(input_dir)

        # Instantiate drivers for each dish and initiate a polling driver timer for each dish
        for dish in self.dm_model.dish_store.dish_list:
            driver = self._instantiate_dish_driver(dish)

            if driver is not None:
                driver.persist_capability = partial(capability_store.set_capability, dish.dsh_id)
                driver.set_trace(self.trace)
                driver.set_pointing_log_dir(Path(App.logs_dir) / "pointing")
                self.dish_drivers[dish.dsh_id] = driver

                # Start the polling driver timer for this dish
                action.set_timer_action(Action.Timer(
                    name=f"driver_timer_{dish.dsh_id}_{type(driver).__name__}", 
                    timer_action=driver.get_poll_interval_ms())) 

        logger.info(f"Dish Manager resynced Dish configuration from directory {input_dir} file {filename}")

        # Set all dishes with operational capability to STANDBY mode if already connected to Telescope Manager
        if self.dm_model.tm_connected == CommunicationStatus.ESTABLISHED:
            self._set_dishes_to_standby()

        return action

    def _set_dishes_to_standby(self):
        """Set all dishes with operational capability to STANDBY mode.
        """
        for dish_id, dish_driver in self.dish_drivers.items():

            # If the dish does not have an operational capability, skip setting to STANDBY
            if dish_driver.get_capability() not in [Capability.OPERATE_FULL, Capability.OPERATE_DEGRADED]:
                continue

            # If the dish cannot auto-transition to STANDBY_FP from its current mode, skip setting to STANDBY
            if dish_driver.get_mode() not in [DishMode.STARTUP, DishMode.STOW]:
                continue

            dish_lock = self._get_dish_lock(dish_id)
            with dish_lock:
                try:
                    dish_driver.set_dish_mode(DishMode.STANDBY_FP)
                except XBase as e:
                    message = f"Dish Manager failed to set STANDBY_FP mode for Dish {dish_id}: {e}"
                    logger.error(dish_driver.set_last_err(message))

    def process_stop_command(self, api_call: dict) -> tuple[str, str]:
        """Process the registered Dish Manager STOP command."""
        dish_id = api_call.get("value")
        logger.info("Dish Manager received STOP command for dish %s", dish_id)

        dish_driver = self.dish_drivers.get(dish_id)
        if dish_driver is None:
            return (
                dmd_protocol.STATUS_ERROR,
                f"Dish Manager cannot stop unknown dish '{dish_id}'",
            )

        dish_lock = self._get_dish_lock(dish_id)
        with dish_lock:
            dish_driver.emergency_stop()

        message = f"Dish Manager stopped movement of Dish {dish_id}"
        logger.warning(message)
        return dmd_protocol.STATUS_SUCCESS, message

    def process_tm_connected(self, event) -> Action:
        """ Processes Telescope Manager connected events.
        """
        logger.info(f"Dish Manager connected to Telescope Manager: {event.remote_addr}")
        self.dm_model.tm_connected = CommunicationStatus.ESTABLISHED

        action = Action()

        # Set all dishes with operational capability to STANDBY mode
        self._set_dishes_to_standby()

        # Send initial status advice message to Telescope Manager
        # Informs TM of current DM status including dish statuses
        tm_adv = self._construct_status_adv_to_tm()
        action.set_msg_to_remote(tm_adv)
        return action

    def process_tm_disconnected(self, event) -> Action:
        """ Processes Telescope Manager disconnected events.
        """
        logger.info(f"Dish Manager disconnected from Telescope Manager: {event.remote_addr}")
        self.dm_model.tm_connected = CommunicationStatus.NOT_ESTABLISHED
        
        action = Action()

        # For each dish driver, set the dish to STOW mode for safety if not already in STOW
        for dish_id, dish_driver in self.dish_drivers.items():

            # If the dish does not have an operational capability, skip setting to STOW
            if dish_driver.get_capability() not in [Capability.OPERATE_FULL, Capability.OPERATE_DEGRADED]:
                continue

            # If the dish cannot auto-transition to STOW from its current mode, skip setting to STOW
            if dish_driver.get_mode() not in [DishMode.STANDBY_LP, DishMode.STANDBY_FP, DishMode.CONFIG, DishMode.OPERATE, DishMode.UNKNOWN]:
                continue

            dish_lock = self._get_dish_lock(dish_id)
            with dish_lock:
                try:
                    dish_driver.set_dish_mode(DishMode.STOW)
                except XBase as e:
                    message = f"Dish Manager failed to set STOW mode for Dish {dish_id} on TM disconnect: {e}"
                    logger.error(dish_driver.set_last_err(message))

        return action

    def process_tm_msg(self, event, api_msg: dict, api_call: dict, payload: bytearray) -> Action:
        """ Processes api messages received on the Telescope Manager service access point (SAP)
            API messages are already translated and validated before being passed to this method.
        """
        logger.info(f"Dish Manager received Telescope Manager {api_call['msg_type']} msg, action code: {api_call['action_code']}, property: {api_call.get('property','')}")

        dish_id = api_msg.get('entity', None)
        dish_driver = self.dish_drivers.get(dish_id, None) if dish_id is not None else None
        dish_lock = self._get_dish_lock(dish_id) if dish_id is not None else None

        action = Action()

        # Validate that we have a valid dish driver and lock for the requested dish id
        if dish_driver is None or dish_lock is None:
            message = f"Dish Manager processing event for dish id {dish_id} without valid driver instance and driver lock"
            logger.error(self.set_last_err(message) + f"\n{api_call}")
            rsp_msg = self._construct_rsp_to_tm(status=dmd_protocol.STATUS_ERROR, message=message, api_msg=api_msg, api_call=api_call)
            action.set_msg_to_remote(rsp_msg)
            return action

        if api_call.get('action_code') == 'set' and api_call.get('property') == tm_dm.PROPERTY_SCAN_START:
            with dish_lock:
                try:
                    value = api_call.get('value')
                    if not isinstance(value, dict):
                        raise ValueError('scan_start requires obs_id, tgt_idx and start_utc')
                    target_id, target = dish_driver.get_target_tuple()
                    if (target is None or target.pointing != PointingType.OFFSET_SCAN or target.scan is None
                            or target.obs_id != value.get('obs_id') or target.tgt_idx != value.get('tgt_idx')):
                        raise ValueError('scan_start does not match the current offset target')
                    start = parse_start_utc(value.get('start_utc'))
                    duplicate = target.scan.start == start
                    if not duplicate:
                        if dish_driver.get_pointing_state() != PointingState.READY or dish_driver.dsh_model.mode != DishMode.OPERATE:
                            raise ValueError('offset target must be READY in OPERATE before arming')
                        if start <= datetime.now(timezone.utc):
                            raise ValueError('offset start_utc has already passed')
                        target.scan.wait_for_start = True
                        target.scan.start = start
                        action.set_timer_action(Action.Timer(
                            name=f"offset_start:{dish_id}",
                            timer_action=max(1, int((start-datetime.now(timezone.utc)).total_seconds()*1000)+1),
                            echo_data={'dish_id': dish_id, 'target_id': target_id, 'start_utc': start.isoformat()}))
                    logger.info("Dish %s armed offset target %s for %s", dish_id, target_id, start.isoformat())
                    response = self._construct_rsp_to_tm(status=dmd_protocol.STATUS_SUCCESS, message='Offset scan armed', api_msg=api_msg, api_call=api_call)
                except (ValueError, XBase) as exc:
                    response = self._construct_rsp_to_tm(status=dmd_protocol.STATUS_ERROR, message=str(exc), api_msg=api_msg, api_call=api_call)
                action.set_msg_to_remote(response)
            return action

        # If the Telescope Manager API call is to set the dish mode
        if api_call.get('action_code','') == 'set' and api_call.get('property','') == tm_dm.PROPERTY_MODE:

            mode = api_call.get('value', None)
            mode = DishMode(mode) if mode is not None else None
            
            # Prevent concurrent access to the dish driver
            with dish_lock:
                try:
                    dish_driver.set_dish_mode(mode) # Handles invalid or None mode internally
                    if mode != DishMode.OPERATE:
                        _, target = dish_driver.get_target_tuple()
                        if target is not None and target.pointing == PointingType.OFFSET_SCAN and target.scan.wait_for_start:
                            target.scan.start = None  # Invalidate any queued scheduled start.
                except XBase as e:
                    message = f"Dish Manager failed to set mode {mode.name if mode is not None else 'None'} for Dish {dish_id}: {e}"
                    logger.error(dish_driver.set_last_err(message))
                    rsp_msg = self._construct_rsp_to_tm(status=dmd_protocol.STATUS_ERROR, message=message, api_msg=api_msg, api_call=api_call)
                    action.set_msg_to_remote(rsp_msg)
                    return action

            message = f"Dish Manager successfully set mode {mode} for Dish {dish_id}."
            rsp_msg = self._construct_rsp_to_tm(status=dmd_protocol.STATUS_SUCCESS, message=message, api_msg=api_msg, api_call=api_call)
            action.set_msg_to_remote(rsp_msg)
            return action

        # If the Telescope Manager API call is to set the dish capability state
        if api_call.get('action_code','') == 'set' and api_call.get('property','') == tm_dm.PROPERTY_CAPABILITY:

            capability = api_call.get('value', None)
            capability = Capability(capability) if capability is not None else None

            # Prevent concurrent access to the dish driver
            with dish_lock:
                try:
                    dish_driver.set_dish_capability(capability) # Handles invalid or None capability internally
                except XBase as e:
                    message = f"Dish Manager failed to set capability {capability.name if capability is not None else 'None'} for Dish {dish_id}: {e}"
                    logger.error(dish_driver.set_last_err(message))
                    rsp_msg = self._construct_rsp_to_tm(status=dmd_protocol.STATUS_ERROR, message=message, api_msg=api_msg, api_call=api_call)
                    action.set_msg_to_remote(rsp_msg)
                    return action

            message = f"Dish Manager successfully set capability {capability} for Dish {dish_id}."
            rsp_msg = self._construct_rsp_to_tm(status=dmd_protocol.STATUS_SUCCESS, message=message, api_msg=api_msg, api_call=api_call)
            action.set_msg_to_remote(rsp_msg)
            return action
  
        # If the Telescope Manager API call is to set a new target for the dish
        if api_call.get('action_code','') == 'set' and api_call.get('property','') == tm_dm.PROPERTY_TARGET:

            # Retrieve the target model and unique target identifier from the API call
            target = TargetModel.from_dict(api_call['value']) if isinstance(api_call.get('value'), dict) else None
            target_id = target.obs_id + f"-{target.tgt_idx}" if target is not None else None

            target_acquired = False
            estimated_slew_duration = 0 if target is None else None
            estimated_tgt_acq_dt = None

            # Prevent concurrent access to the dish driver
            with dish_lock:
                try:
                    # If no target is provided, clear the current target and set dish to STANDBY mode
                    if target is None or target_id is None:
                        dish_driver.clear_target_tuple()
                        dish_driver.set_dish_mode(DishMode.STANDBY_FP)

                    # Else if a valid target is provided, set the new target and set dish to OPERATE mode (it will initiate slewing if necessary) 
                    elif target is not None and target_id is not None:
                        current_target = dish_driver.dsh_model.target
                        target_already_configured = (
                            dish_driver.dsh_model.tgt_id == target_id
                            and current_target is not None
                            and current_target.to_dict() == target.to_dict()
                        )

                        if target_already_configured and dish_driver.dsh_model.mode == DishMode.OPERATE:
                            logger.info(f"Dish Manager received duplicate target set for already configured target {target_id} on Dish {dish_id}.")
                        else:
                            dish_driver.set_target_tuple(target_id, target)
                            dish_driver.set_dish_mode(DishMode.OPERATE)

                        # If the dish is already on target, we can indicate that in the response to TM so the OET workflow can be optimized accordingly 
                        target_acquired = dish_driver.get_pointing_state() == PointingState.READY

                        try:
                            estimated_slew_duration = dish_driver.estimate_slew_duration()
                            if estimated_slew_duration is not None:
                                estimated_tgt_acq_dt = datetime.now(timezone.utc) + timedelta(
                                    seconds=estimated_slew_duration
                                )

                                # Keep the estimate in the authoritative Dish
                                # Manager model so periodic status snapshots do
                                # not erase the value recorded by Telescope
                                # Manager from this response.  Once the target
                                # is acquired, the driver replaces it with the
                                # actual acquisition time.
                                if not target_acquired:
                                    dish_driver.dsh_model.tgt_acq_dt = estimated_tgt_acq_dt
                                    dish_driver.dsh_model.last_update = datetime.now(timezone.utc)
                        except Exception as e:
                            # A driver-specific estimate is advisory and must not turn an
                            # otherwise accepted target command into a failed request.
                            logger.warning("Dish Manager could not estimate slew duration for Dish %s: %s", dish_id, e)

                    else:
                        raise XSoftwareFailure(f"Invalid target provided to set for dish {dish_id}\n{api_call}")

                except XBase as e:
                    message = f"Dish Manager failed to set target id {target_id if target_id is not None else 'None'} in observation " \
                     f"{target.obs_id if target is not None else 'None' } for Dish {dish_id}: {e}"

                    # Known failures return a correlated error to TM. Unexpected
                    # exceptions propagate to the application's error handler.
                    logger.exception(dish_driver.set_last_err(message))
                    dish_driver.clear_target_tuple()
                    rsp_msg = self._construct_rsp_to_tm(status=dmd_protocol.STATUS_ERROR, message=message, api_msg=api_msg, api_call=api_call)
                    action.set_msg_to_remote(rsp_msg)
                    return action

            message = f"Dish Manager set target {target_id if target_id is not None else 'None'} for Dish {dish_id}."
            logger.info(message + f"\n{target.to_dict() if target is not None else 'No Target'}")
            rsp_msg = self._construct_rsp_to_tm(
                status=dmd_protocol.STATUS_SUCCESS,
                message=message,
                api_msg=api_msg,
                api_call=api_call,
                include_obs_data=target_acquired,
                slew={
                    "estimated_duration": estimated_slew_duration,
                    "estimated_tgt_acq_dt": (
                        estimated_tgt_acq_dt.isoformat()
                        if estimated_tgt_acq_dt is not None
                        else None
                    ),
                },
            )
            action.set_msg_to_remote(rsp_msg)

            # An already-on-target slew has no later SLEW-to-READY transition.
            # Send the acquired DishModel immediately so TM can persist both
            # tgt_acq_dt and the corresponding pointing_altaz on the scans.
            if target_acquired:
                self._send_status_adv_to_tm(
                    action=action,
                    target_id=target_id,
                    target=target,
                    status=dmd_protocol.STATUS_SUCCESS,
                    message=f"Dish {dish_id} is already at target {target_id}.",
                    dish_id=dish_id,
                )

        # If the Telescope Manager API call is to get pointing information for a dish
        if api_call.get('action_code','') == 'get' and api_call.get('property','') == tm_dm.PROPERTY_POINTING:
            try:
                pointing_data = dish_driver.get_pointing_for_time_range(api_call.get('value', None))
            except XBase as e:
                message = f"Dish Manager failed to get pointing data for Dish {dish_id}: {e}"
                logger.error(dish_driver.set_last_err(message))
                rsp_msg = self._construct_rsp_to_tm(status=dmd_protocol.STATUS_ERROR, message=message, api_msg=api_msg, api_call=api_call)
                action.set_msg_to_remote(rsp_msg)
                return action

            message = f"Dish Manager retrieved pointing data for Dish {dish_id}."
            logger.info(message)
            rsp_msg = self._construct_rsp_to_tm(
                status=dmd_protocol.STATUS_SUCCESS,
                message=message,
                value=pointing_data,
                api_msg=api_msg,
                api_call=api_call
            )
            action.set_msg_to_remote(rsp_msg)

        return action

    def process_ws_connected(self, event) -> Action:
        """ Processes Weather Station connected events.
        """
        logger.info(f"Dish Manager connected to Weather Station: {event.remote_addr}")
        self.dm_model.ws_connected = CommunicationStatus.ESTABLISHED
        
        action = Action()
        return action

    def process_ws_disconnected(self, event) -> Action:
        """ Processes Weather Station disconnected events.
        """
        logger.info(f"Dish Manager disconnected from Weather Station: {event.remote_addr}")
        self.dm_model.ws_connected = CommunicationStatus.NOT_ESTABLISHED
        
        action = Action()
        return action

    def process_ws_msg(self, event, api_msg: dict, api_call: dict, payload: bytearray) -> Action:
        """ Processes messages received on the Weather Station service access point (SAP)
            API messages are already translated and validated before being passed to this method.
        """
        logger.debug(f"Dish Manager received Weather Station msg, action code: {api_call['msg_type']}")

        action = Action()

        # For demonstration, we will just log the weather station data received and include it in the status update to TM
        weather = api_call.get('value', None)

        weather = WeatherData.from_dict(api_call['value']) if api_call['value'] is not None and isinstance(api_call['value'], dict) else None
        self.dm_model.weather_store.append(weather) if weather is not None else None
        return action

    def _process_weather_alarm(self, action: Action) -> Action:
        """ Processes weather alarm events triggered by the Weather Station model when a weather threshold is breached.
        """

        if not self.dm_model.weather_store.is_ws_monitoring_enabled():
            return action

        prev_alarm_status = self.alarm_triggered
        self.alarm_triggered = True

        # For each dish driver, set the dish to STOW mode for safety if not already in STOW
        for dish_id, dish_driver in self.dish_drivers.items():

            # If the dish is already in STOW mode (or other mode that prevents transitioning to STOW), skip setting to STOW
            if dish_driver.get_mode() in [DishMode.STOW, DishMode.MAINTENANCE, DishMode.SHUTDOWN, DishMode.STARTUP]:
                continue
            
            # If the dish does not have an operational capability, skip setting to STOW
            if dish_driver.get_capability() not in [Capability.OPERATE_FULL, Capability.OPERATE_DEGRADED]:
                continue

            dish_lock = self._get_dish_lock(dish_id)
            with dish_lock:
                try:
                    dish_driver.set_weather_alarm(True)
                    dish_driver.set_dish_mode(DishMode.STOW)
                except XBase as e:
                    message = f"Dish Manager failed to set STOW mode for Dish {dish_id} on weather alarm: {e}"
                    logger.error(dish_driver.set_last_err(message))

        # If the weather alarm status has just transitioned to True, then inform the Telescope Manager
        if not prev_alarm_status and self.alarm_triggered:
            self.dm_model.weather_store.trigger_dt = datetime.now(timezone.utc)
            self._log_alarm_event(event_type="transition", active=True)
            self._send_status_adv_to_tm(action=action, message="Dish Manager weather alarm threshold breached")
        
        return action

    def _revert_weather_alarm(self, action: Action) -> Action:
        """ Reverts weather alarm state when weather conditions return to safe levels.
        """

        if not self.dm_model.weather_store.is_ws_monitoring_enabled():
            return action

        prev_alarm_status = self.alarm_triggered

        # For each dish driver, revert the weather alarm state to False
        for dish_id, dish_driver in self.dish_drivers.items():

            if dish_driver.get_weather_alarm() == False:
                continue

            dish_lock = self._get_dish_lock(dish_id)
            with dish_lock:
                try:
                    dish_driver.set_weather_alarm(False)
                    dish_driver.set_dish_mode(DishMode.STANDBY_FP)
                except XBase as e:
                    logger.error(dish_driver.set_last_err(f"Dish Manager failed to revert weather alarm state for Dish {dish_id}: {e}"))

        self.alarm_triggered = False
        if prev_alarm_status and not self.alarm_triggered:
            self._log_alarm_event(event_type="transition", active=False)
            self._send_status_adv_to_tm(action=action, message="Dish Manager weather alarm cleared, conditions back to safe levels")

        return action

    def process_timer_event(self, event) -> Action:
        """ Processes timer events.
        """
        logger.debug(f"Dish Manager timer event: {event}")

        action = Action()

        if event.name.startswith('offset_start:'):
            data = event.user_ref
            dish_id = data['dish_id']
            driver = self.dish_drivers.get(dish_id)
            if driver is None:
                return action
            with self._get_dish_lock(dish_id):
                target_id, target = driver.get_target_tuple()
                start = parse_start_utc(data['start_utc'])
                if (target is None or target.pointing != PointingType.OFFSET_SCAN
                        or target_id != data['target_id'] or target.scan.start != start
                        or driver.dsh_model.mode != DishMode.OPERATE
                        or driver.get_pointing_state() != PointingState.READY):
                    return action
                remaining = (start-datetime.now(timezone.utc)).total_seconds()
                if remaining > 0:
                    action.set_timer_action(Action.Timer(name=event.name,
                        timer_action=max(1, int(remaining*1000)+1), echo_data=data))
                    return action
                status = dmd_protocol.STATUS_SUCCESS
                message = f'Dish {dish_id} starting offset scan at scheduled epoch {start.isoformat()}'
                try:
                    driver.scan()
                    logger.info(message)
                except XBase as exc:
                    status = dmd_protocol.STATUS_ERROR
                    message = str(exc)
                self._send_status_adv_to_tm(action, target_id, target, status, message, dish_id=dish_id)
            return action

        # Handle a driver timer e.g. driver_timer_dsh001_MD01Driver
        if "driver_timer" in event.name:

            # Extract dish id from the timer event name
            dish_id = event.name.split("_")[2]
            dish_driver = self.dish_drivers.get(dish_id, None) if dish_id is not None else None
            dish_lock = self._get_dish_lock(dish_id) if dish_id is not None else None

            if dish_driver is None or dish_lock is None:
                message = f"Dish Manager driver timer event {event.name} for dish id {dish_id} without valid driver instance and driver lock"
                raise XSoftwareFailure(self.set_last_err(message) + f"\n{event}")

            # If weather station monitoring is enabled
            if self.dm_model.weather_store.is_ws_monitoring_enabled():

                # If a weather threshold has been breached, process the weather alarm
                if self.dm_model.weather_store.alarm():
                    self._process_weather_alarm(action) # Set dish to STOW mode if a weather threshold is breached
                else:
                    self._revert_weather_alarm(action)  # Revert to STANDBY_FP mode if weather thresholds are no longer breached

            with dish_lock:

                # Retrieve the target model and unique target identifier from the driver
                target_id, target = dish_driver.get_target_tuple()

                # Remember whether this poll is the one that completes a slew.
                previous_pointing_state = dish_driver.get_pointing_state()

                if (target is not None and target.pointing == PointingType.OFFSET_SCAN
                        and getattr(getattr(target, 'scan', None), 'wait_for_start', False) and target.scan.start is not None
                        and previous_pointing_state == PointingState.READY
                        and dish_driver.dsh_model.mode == DishMode.OPERATE):
                    # Do not start a blocking controller STATUS transaction
                    # across T0; the dedicated start event owns this transition.
                    action.set_timer_action(Action.Timer(name=event.name,
                        timer_action=dish_driver.get_poll_interval_ms()))
                    return action

                # Get latest AltAz from the dish driver called regardless of the current pointing state or dish mode
                try:
                    dish_driver.get_current_altaz()
                except XBase as e:
                    logger.error(dish_driver.set_last_err(f"Dish Manager failed to get current AltAz for Dish {dish_id}: {e}"))

                # Review dish health state to determine if action is needed
                if dish_driver.get_health_state() == HealthState.FAILED:

                    self._log_pointing(dish_driver.dsh_model)

                    self._send_status_adv_to_tm(action=action, target_id=target_id, target=target, status=dmd_protocol.STATUS_ERROR, message=f"Dish {dish_id} health state is FAILED", dish_id=dish_id)

                    # Tone down the driver poll rate to once per minute to reduce log spam until the issue is resolved
                    action.set_timer_action(
                        Action.Timer(
                            name=f"driver_timer_{dish_id}_{type(dish_driver).__name__}",
                            timer_action=60000,
                        )
                    )
                    return action

                # If the dish pointing state transitioned to READY, it means we have reached the desired slew position.
                # Drift drivers never slew to a new position, so suppress READY status spam for those drivers.
                # A physical driver can still need to slew to the fixed position of a DRIFT_SCAN target; report
                # that SLEW-to-READY transition once so TM/OET can finish configuring the observation.
                # Pointing state would be SLEW if still slewing or TRACK if already tracking (if necessary).
                if (
                    target is not None
                    and dish_driver.dsh_model.mode == DishMode.OPERATE
                    and dish_driver.get_pointing_state() == PointingState.READY
                    and dish_driver.dsh_model.driver_type != DriverType.DRIFT
                    and (
                        target.pointing != PointingType.DRIFT_SCAN
                        or previous_pointing_state == PointingState.SLEW
                    )
                ):
                    logger.debug(f"Dish Manager reached slew target and is now in READY state for target {target} acquisition with Dish {dish_id}.")

                    status = dmd_protocol.STATUS_SUCCESS
                    msg = f"Dish {dish_id} reached slew target and is now in READY state for target {target_id} acquisition."

                    # If we need to track the target, tell the driver to track to it
                    if target.pointing in [PointingType.SIDEREAL_TRACK, PointingType.NON_SIDEREAL_TRACK]:                         
                        try:
                            dish_driver.track()
                        except XBase as e:
                            status = dmd_protocol.STATUS_ERROR
                            msg = f"Dish Manager failed to track for Dish {dish_id} to target {target_id} in observation {target.obs_id}: {e}"
                            logger.error(dish_driver.set_last_err(msg))

                    # Else if we are doing an offset or five point scan, tell the driver to scan it
                    elif target.pointing in [PointingType.OFFSET_SCAN, PointingType.FIVE_POINT_SCAN]:
                        if not (target.pointing == PointingType.OFFSET_SCAN and getattr(getattr(target, 'scan', None), 'wait_for_start', False)):
                            target.start_scan()
                            try:
                                dish_driver.scan()
                            except XBase as e:
                                status = dmd_protocol.STATUS_ERROR
                                msg = f"Dish Manager failed to scan for Dish {dish_id} for target {target_id} in observation {target.obs_id}: {e}"
                                logger.error(dish_driver.set_last_err(msg))
                    if not (target.pointing == PointingType.OFFSET_SCAN and getattr(getattr(target, 'scan', None), 'wait_for_start', False) and previous_pointing_state == PointingState.READY):
                        self._send_status_adv_to_tm(action, target_id, target, status, msg, dish_id=dish_id)

                elif target is not None and dish_driver.get_pointing_state() == PointingState.TRACK:                     
                    try:
                        dish_driver.track()  # Continue tracking the target
                    except XBase as e:
                        message = f"Dish Manager failed to track for Dish {dish_id} to target {target_id} in observation {target.obs_id}: {e}"
                        logger.error(dish_driver.set_last_err(message))
                        self._send_status_adv_to_tm(
                            action,
                            target_id,
                            target,
                            dmd_protocol.STATUS_ERROR,
                            message,
                            dish_id=dish_id,
                        )

                elif target is not None and dish_driver.get_pointing_state() == PointingState.SCAN:                     
                    try:
                        dish_driver.scan()  # Continue scanning the target
                    except XBase as e:
                        message = f"Dish Manager failed to scan for Dish {dish_id} for target {target_id} in observation {target.obs_id}: {e}"
                        logger.error(dish_driver.set_last_err(message))
                        self._send_status_adv_to_tm(
                            action,
                            target_id,
                            target,
                            dmd_protocol.STATUS_ERROR,
                            message,
                            dish_id=dish_id,
                        )

                # Record one consistent pointing snapshot for every completed
                # driver-timer poll while the per-dish model lock is held.
                self._log_pointing(dish_driver.dsh_model)

        # Restart the driver timer for the dish    
        action.set_timer_action(Action.Timer(
            name=f"driver_timer_{dish_id}_{type(dish_driver).__name__}", 
            timer_action=dish_driver.get_poll_interval_ms())) 
       
        return action

    def process_status_event(self, event) -> Action:
        """ Processes status update events.
        """
        self.get_app_processor_state()
        self._refresh_weather_alarm_metrics()

        action = self._send_status_adv_to_tm()
        return action

    def get_health_state(self) -> HealthState:
        """ Returns the current health state of this application.
        """
        if self.dm_model.tm_connected != CommunicationStatus.ESTABLISHED:
            message = "Dish Manager health status set to DEGRADED: Telescope Manager not connected"
            self.set_last_err(message)
            return HealthState.DEGRADED
        else:
            return HealthState.OK

    def _construct_status_adv_to_tm(self, status=None, message=None, dish_id=None) -> APIMessage:
        """ Constructs a status advice message for the Telescope Manager.
        """
        tm_adv = APIMessage(api_version=self.tm_api.get_api_version())
        dm_status = self.dm_model.to_dict()

        # Keep full-rate samples local; forward bounded display history and summaries.
        weather_store = dm_status.get("weather_store")
        if isinstance(weather_store, dict):
            weather_store["weather_data"] = []
            source = getattr(self.dm_model, 'weather_store', None)
            weather_store["weather_history"] = source.get_display_history() if source is not None else []
            weather_store["weather_metrics"] = source.get_display_metrics() if source is not None else {}

        tm_adv.set_json_api_header(
            api_version=self.tm_api.get_api_version(), 
            dt=datetime.now(timezone.utc), 
            from_system=self.dm_model.app.app_name, 
            to_system="tm",
            entity=dish_id,
            api_call={
                "msg_type": "adv", 
                "action_code": "set", 
                "property": dmd_protocol.PROPERTY_STATUS,
                "value": dm_status, 
                "status": dmd_protocol.STATUS_SUCCESS if status is None else status,
                "message": "Dish Manager status update" if message is None else message
            })
        return tm_adv

    def _send_status_adv_to_tm(self, action=None, target_id=None, target=None, status=None, message=None, dish_id=None) -> Action:
        """ Sends a status advice message to the Telescope Manager if connected.
        """
        action = Action() if action is None else action

        if self.dm_model.tm_connected == CommunicationStatus.ESTABLISHED:

            tm_adv = self._construct_status_adv_to_tm(status=status, message=message, dish_id=dish_id)

            # Setting the Obs ID will trigger the Observation Execution Tool to review the observation state
            if target is not None and target_id is not None:
                api_call = tm_adv.get_api_call()
                api_call['obs_data'] = {'obs_id': target.obs_id, 'target_id': target_id}

            action.set_msg_to_remote(tm_adv)
            
        return action

    def _construct_rsp_to_tm(self, status: int, message: str, value: Any = None, api_msg: dict | None = None, api_call: dict | None = None, include_obs_data: bool = False, slew: dict | None = None) -> APIMessage:
        """ Constructs a response message to the Telescope Manager.
        """
        api_msg = api_msg or {}
        api_call = api_call or {}
        # Prepare rsp msg to tm containing result of an api call
        tm_rsp = APIMessage(api_msg=api_msg, api_version=self.tm_api.get_api_version())

        tm_rsp.switch_from_to()
        tm_rsp_api_call = {
            "msg_type": "rsp", 
            "action_code": api_call['action_code'], 
            "status": status, 
        }
        if api_call.get('property') is not None:
            tm_rsp_api_call["property"] = api_call['property']

        if value is not None:
            tm_rsp_api_call["value"] = value
        elif api_call.get('value') is not None:
            tm_rsp_api_call["value"] = api_call['value']

        # Exclude obs_data on successful set-target unless the dish is already on target.
        # In the usual case set-target leads to a slew/track/scan acquisition and a later status update
        # is used to trigger the TM/OET workflow review. If no acquisition is needed, keep obs_data here.
        if ("obs_data" in api_call
            and (
                status == dmd_protocol.STATUS_ERROR
                or api_call.get('property') != tm_dm.PROPERTY_TARGET
                or include_obs_data
            )
        ):
            tm_rsp_api_call["obs_data"] = api_call["obs_data"]

        if message is not None:
            tm_rsp_api_call["message"] = message

        if slew is not None:
            tm_rsp_api_call["slew"] = slew

        tm_rsp.set_api_call(tm_rsp_api_call)  
        return tm_rsp

    def _refresh_weather_alarm_metrics(self):
        """Refresh rolling weather alarm response metrics at most once per hour."""
        now = datetime.now(timezone.utc)
        current_hour = now.replace(minute=0, second=0, microsecond=0)

        if self.last_alarm_metrics_refresh_hour == current_hour:
            return

        metrics = get_alarm_rsp_efficiency(
            log_dir=str(Path(App.logs_dir).expanduser() / "alarm"),
            log_name=self.app_model.app_name,
            start_period=now - timedelta(days=30),
            end_period=now,
        )

        self.dm_model.weather_store.last_mth_alarm_count = metrics["alarm_count"]
        self.dm_model.weather_store.last_mth_alarm_activated = metrics["downtime_sec"] / 60.0
        self.dm_model.weather_store.last_mth_alarm_deactivated = metrics["uptime_sec"] / 60.0
        self.dm_model.weather_store.last_mth_alarm_mtta = metrics["mean_time_to_alarm_sec"] / 60.0
        self.dm_model.weather_store.last_mth_alarm_mttr = metrics["mean_time_to_recovery_sec"] / 60.0

        self.last_alarm_metrics_refresh_hour = current_hour

    def get_alarm_logger(self) -> logging.Logger:
        """Get a dedicated rotating logger for weather alarm transitions."""
        log_dir = Path(App.logs_dir).expanduser() / "alarm"
        log_dir.mkdir(parents=True, exist_ok=True)

        logger_name = f"{self.app_model.app_name}.alarm"
        alarm_logger = logging.getLogger(logger_name)
        alarm_logger.setLevel(logging.INFO)
        alarm_logger.propagate = False
        alarm_logger.handlers.clear()

        handler = TimedRotatingFileHandler(
            filename=os.path.join(log_dir, f"{self.app_model.app_name}.log"),
            when="midnight",
            interval=1,
            backupCount=731,
            encoding="utf-8",
            utc=True,
        )
        handler.suffix = "%Y-%m-%d"
        formatter = logging.Formatter("%(asctime)s UTC | %(levelname)s | %(message)s")
        formatter.converter = time.gmtime
        handler.setFormatter(formatter)
        alarm_logger.addHandler(handler)
        return alarm_logger

    def get_pointing_logger(self) -> logging.Logger:
        """Get the dedicated daily rotating dish-pointing logger."""
        log_dir = Path(App.logs_dir).expanduser() / "pointing"
        log_dir.mkdir(parents=True, exist_ok=True)

        logger_name = f"{self.app_model.app_name}.pointing"
        pointing_logger = logging.getLogger(logger_name)
        pointing_logger.setLevel(logging.INFO)
        pointing_logger.propagate = False
        pointing_logger.handlers.clear()

        handler = TimedRotatingFileHandler(
            filename=os.path.join(log_dir, f"{self.app_model.app_name}.log"),
            when="midnight",
            interval=1,
            backupCount=30,
            encoding="utf-8",
            utc=True,
        )
        handler.suffix = "%Y-%m-%d"
        formatter = logging.Formatter("%(asctime)s UTC | %(message)s")
        formatter.converter = time.gmtime
        handler.setFormatter(formatter)
        pointing_logger.addHandler(handler)
        return pointing_logger

    def _log_pointing(self, dish_model) -> None:
        """Write state, Alt/Az and measured target offset/position angle (degrees)."""
        pointing_altaz = dish_model.pointing_altaz if isinstance(dish_model.pointing_altaz, dict) else {}
        desired_altaz = dish_model.desired_altaz if isinstance(dish_model.desired_altaz, dict) else {}

        self.pointing_logger.info(
            "%s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s",
            dish_model.dsh_id,
            dish_model.capability.name,
            dish_model.mode.name,
            dish_model.pointing_state.name,
            dish_model.health.name,
            fmt_pointing_value(pointing_altaz.get("az")),
            fmt_pointing_value(pointing_altaz.get("alt")),
            fmt_pointing_value(desired_altaz.get("az")),
            fmt_pointing_value(desired_altaz.get("alt")),
            fmt_pointing_value(dish_model.pointing_offset),
            fmt_pointing_value(dish_model.pointing_position_angle),
        )

    def _log_alarm_event(self, event_type: str, active: bool = None, reason: str = None):
        """Log a weather alarm event and current alarm metrics.

        Parameters:
            event_type: ``transition`` or ``snapshot``.
            active: Explicit alarm state for transition events.
            reason: Optional reason label for snapshot events, e.g. ``startup``.
        """
        if event_type == "transition":
            state = "ACTIVE" if active else "CLEAR"
            self.alarm_logger.info(f"WeatherAlarm transition state={state}")
        elif event_type == "snapshot":
            metrics = self.dm_model.weather_store.get_alarm_metrics()
            state = "ACTIVE" if metrics["alarm_triggered"] else "CLEAR"
            snapshot_reason = reason or "snapshot"
            self.alarm_logger.info(f"WeatherAlarm snapshot reason={snapshot_reason} state={state}")
        else:
            message = f"Unsupported weather alarm event type: {event_type}"
            raise ValueError(self.set_last_err(message))

        self.alarm_logger.info("WeatherAlarm metrics " + self.dm_model.weather_store.format_alarm_metrics())

# Runs tests: pytest dsh/dm.py -v -s 
# -v for verbose output (or -vv or -vvv for more verbosity)
# -s to show print output

def test_get_desired_altaz(dm, md01_driver):
    
    # Test sidereal target
    target_sidereal = TargetModel(
        id="sidereal001",
        pointing=PointingType.SIDEREAL_TRACK,
        sky_coord=SkyCoord(ra=180.0*u.deg, dec=45.0*u.deg, frame='icrs')
    )
    altaz_sidereal = dm._get_desired_altaz(target_sidereal, md01_driver)
    print(altaz_sidereal)
    assert hasattr(altaz_sidereal, 'alt') and hasattr(altaz_sidereal, 'az')
 
    # Test non-sidereal target
    target_nonsidereal = TargetModel(
        id="mars",
        pointing=PointingType.NON_SIDEREAL_TRACK
    )
    altaz_nonsidereal = dm._get_desired_altaz(target_nonsidereal, md01_driver)
    print(altaz_nonsidereal)
    assert hasattr(altaz_nonsidereal, 'alt') and hasattr(altaz_nonsidereal, 'az')
 
    # Test drift scan target
    target_drift = TargetModel(
        id="drift001",
        pointing=PointingType.DRIFT_SCAN,
        altaz=AltAz(alt=30.0*u.deg, az=150.0*u.deg)
    )
    altaz_drift = dm._get_desired_altaz(target_drift, md01_driver)
    print(altaz_drift)
    assert hasattr(altaz_drift, 'alt') and hasattr(altaz_drift, 'az')      

def main():
    dm = DM()
    with dm.running():
        if dm.is_headless():
            logger.info("Dish Manager running in headless mode; skipping dish and weather displays.")
            dm.wait_for_stop()
            return

        display_period_sec = 1.0

        while not dm.stop_requested:
            time_start = time.monotonic()

            for dish_id, dish_driver in dm.dish_drivers.items():
                dish_display = dm._get_dish_display(dish_id, dish_driver)
                if not dish_display.get_is_active():
                    continue # Dish display for dish has been deactivated, continue to next dish

                dish_display.display()

            if dm.dm_model.weather_store.is_ws_monitoring_enabled():
                for ws_id in dm.dm_model.weather_store.get_station_ids():
                    weather_display = dm._get_weather_display(ws_id)
                    if not weather_display.get_is_active():
                        continue

                    weather_display.display()

            # Adjust display period up or down based on processing time
            time_elapsed = time.monotonic() - time_start

            if time_elapsed > display_period_sec:
                display_period_sec += 1.0 
                logger.warning(f"Dish Manager dish display loop took {time_elapsed:.3f} seconds to execute, extending display period to {display_period_sec} seconds")
            elif time_elapsed < display_period_sec - 2.0:
                display_period_sec = max(1.0, display_period_sec - 2.0)
                logger.info(f"Dish Manager dish display loop took {time_elapsed:.3f} seconds to execute, shortening display period to {display_period_sec} seconds")

            dm.wait_for_stop(max(0.0, display_period_sec - time_elapsed)) # Update on an approximately 1 second cadence
                

if __name__ == "__main__":
    main()
