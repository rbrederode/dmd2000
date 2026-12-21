"""OST HTTP endpoints hosted by WEB; no telescope execution dependencies."""
import logging
import os
import sqlite3

from flask import Blueprint, current_app, jsonify, request
from werkzeug.exceptions import HTTPException

from obs.ost import OSTStore, OSTError, utc
from web.profile_store import ProfileStoreError

logger = logging.getLogger(__name__)


def attach_execution_status(reservations, directory):
    """Join saved results to reservations without altering booking or availability state."""
    from obs.catalogue import list_observations

    bookings = {row['observation_id']: row for row in reservations
                if row['status'] == 'BOOKED' and row['type'] == 'BOOKING' and row['observation_id']}
    if not bookings or not directory:
        return
    catalogue = list_observations(directory, bookings=bookings)
    if catalogue.status != 'success':
        return
    # As in Executions, prefer the most recently updated copy in the archive.
    newest = {}
    for entry in catalogue.payload['observations']:
        if entry.get('error'):
            continue
        key = entry['id']
        if key not in newest or int(entry['revision']) > int(newest[key]['revision']):
            newest[key] = entry
    for key, entry in newest.items():
        if entry['completed']:
            bookings[key]['execution_status'] = 'COMPLETE'
        elif entry['state'] in ('ABORTED', 6):
            bookings[key]['execution_status'] = 'ABORTED'
        elif entry['state'] in ('FAULT', 9):
            bookings[key]['execution_status'] = 'FAULT'


def register_ost(app, authenticate, profile_directory, scan_store_directory):
    api = Blueprint('ost', __name__, url_prefix='/api/ost')

    def store():
        return OSTStore(current_app.config.get('OST_DATABASE') or os.getenv('DMD_OST_DB'),
                        current_app.config.get('OST_ENVIRONMENT') or os.getenv('DMD_OST_ENV', 'observatory-live'))

    def dishes():
        from web.dish_store import DishProfileStore
        directory = profile_directory()
        values, _ = DishProfileStore(directory).read()
        return directory.name, values

    def actor():
        # Supplied by the authenticated private console, never by its browser.
        # Token-authenticated automation can identify itself with this header.
        value = request.headers.get('X-OST-Actor', 'api')
        if not value.strip() or len(value) > 128:
            raise OSTError('Invalid booking actor')
        return value

    @api.before_request
    def authenticated():
        authenticate()

    @api.after_request
    def no_cache(response):
        response.headers['Cache-Control'] = 'no-store'
        return response

    @api.errorhandler(OSTError)
    @api.errorhandler(ProfileStoreError)
    def invalid(error):
        return jsonify(status='error', message=str(error), code=error.code), error.status

    @api.errorhandler(HTTPException)
    def http_error(error):
        return jsonify(status='error', message=error.description, code='invalid_request'), error.code

    @api.errorhandler(sqlite3.Error)
    @api.errorhandler(OSError)
    def storage_error(error):
        logger.exception('OST storage unavailable')
        return jsonify(status='error', message='Scheduling storage is unavailable; refresh before retrying a change',
                       code='storage_unavailable'), 503

    def success(payload, message='Schedule retrieved', status=200):
        return jsonify(status='success', message=message, payload=payload), status

    @api.get('/settings')
    def settings():
        profile, values = dishes()
        return success(dict(**store().settings(), profile=profile,
                            dishes=[{k: d.get(k) for k in ('dsh_id', 'short_desc', 'dig_id')} for d in values]))

    @api.get('/calendar')
    def calendar():
        if set(request.args) - {'start', 'end', 'dsh_id'}:
            raise OSTError('Use start, end and optional dsh_id')
        profile, values = dishes()
        result = store().calendar(request.args.get('start'), request.args.get('end'), values, request.args.get('dsh_id'))
        attach_execution_status(result['reservations'], scan_store_directory())
        return success(dict(result, profile=profile))

    @api.post('/estimate')
    def estimate():
        body = request.get_json()
        if not isinstance(body, dict) or set(body) != {'observation', 'dsh_id', 'start', 'end'}:
            raise OSTError('Supply an observation, dish, start and end')
        _, values = dishes()
        dish = next((d for d in values if d['dsh_id'] == body['dsh_id']), None)
        if dish is None:
            raise OSTError('Choose a dish in the current configuration profile')
        _, timing = OSTStore.plan(body['observation'], dish, utc(body['start']), utc(body['end']))
        return success(timing, 'Observation duration estimated')

    @api.post('/bookings')
    def create():
        _, values = dishes()
        return success({'booking': store().save(request.get_json(), values, actor())}, 'Reservation saved', 201)

    @api.route('/bookings/<identifier>', methods=['GET', 'PATCH'])
    def booking(identifier):
        if request.method == 'GET':
            record = store().get(identifier)
            attach_execution_status([record], scan_store_directory())
            return success({'booking': record})
        _, values = dishes()
        return success({'booking': store().save(request.get_json(), values, actor(), identifier)}, 'Reservation updated')

    @api.post('/bookings/<identifier>/cancel')
    def cancel(identifier):
        body = request.get_json()
        if not isinstance(body, dict) or set(body) != {'revision'}:
            raise OSTError('Supply only the booking revision')
        return success({'booking': store().cancel(identifier, body['revision'], actor())}, 'Reservation cancelled')

    app.register_blueprint(api)
