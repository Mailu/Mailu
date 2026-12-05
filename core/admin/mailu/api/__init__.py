from flask import redirect, url_for, Blueprint
from flask_restx import apidoc
from . import v1 as APIv1
from . import simplelogin
from . import scim

def register(app, web_api_root):

    if app.config['SCIM_TOKEN']:
        app.register_blueprint(scim.blueprint, url_prefix=f'{web_api_root}/scim/v2')

    APIv1.app = app
    # register api bluprint(s)
    apidoc.apidoc.url_prefix = f'{web_api_root}/v{int(APIv1.VERSION)}'
    APIv1.api_token = app.config['API_TOKEN']
    if app.config['API_TOKEN'] != '':
        # Register SimpleLogin-compatible endpoint (non-versioned for Bitwarden)
        app.register_blueprint(simplelogin.blueprint, url_prefix=f'{web_api_root}')
        app.register_blueprint(APIv1.blueprint, url_prefix=f'{web_api_root}/v{int(APIv1.VERSION)}')

        # add redirect to current api version
        redirect_api = Blueprint('redirect_api', __name__)
        @redirect_api.route('/')
        def redir():
            return redirect(url_for(f'{APIv1.blueprint.name}.root'))
        app.register_blueprint(redirect_api, url_prefix=f'{web_api_root}')

        # swagger ui config
        app.config.SWAGGER_UI_DOC_EXPANSION = 'list'
        app.config.SWAGGER_UI_OPERATION_ID = True
        app.config.SWAGGER_UI_REQUEST_DURATION = True
        app.config.RESTX_MASK_SWAGGER = False
    else:
        api = Blueprint('api', __name__)
        @api.route('/', defaults={'path': ''})
        @api.route('/<path:path>')
        def api_token_missing(path):
            return "<p>Error: API_TOKEN is not configured</p>", 500
        app.register_blueprint(api, url_prefix=f'{web_api_root}')
