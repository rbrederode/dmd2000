"""OST HTTP endpoints hosted by WEB; no telescope execution dependencies."""
import logging
import os
import sqlite3

from flask import Blueprint, current_app, jsonify, request
from werkzeug.exceptions import HTTPException

from obs.ost import OSTStore, OSTError
from web.profile_store import ProfileStoreError

logger = logging.getLogger(__name__)


def register_ost(app, authenticate, profile_directory):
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
        return success(dict(result, profile=profile))

    @api.post('/bookings')
    def create():
        _, values = dishes()
        return success({'booking': store().save(request.get_json(), values, actor())}, 'Reservation saved', 201)

    @api.route('/bookings/<identifier>', methods=['GET', 'PATCH'])
    def booking(identifier):
        if request.method == 'GET':
            return success({'booking': store().get(identifier)})
        _, values = dishes()
        return success({'booking': store().save(request.get_json(), values, actor(), identifier)}, 'Reservation updated')

    @api.post('/bookings/<identifier>/cancel')
    def cancel(identifier):
        body = request.get_json()
        if not isinstance(body, dict) or set(body) != {'revision'}:
            raise OSTError('Supply only the booking revision')
        return success({'booking': store().cancel(identifier, body['revision'], actor())}, 'Reservation cancelled')

    app.register_blueprint(api)
