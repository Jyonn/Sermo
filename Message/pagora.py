import requests
from django.views import View
from smartdjango import analyse

from Message.params import MessageParams
from Message.providers import pagora
from utils import auth
from utils.middleware import APIPacker


class PagoraSharePreviewView(View):
    @auth.require_user
    @analyse.json(MessageParams.preview_text)
    def post(self, request):
        try:
            result = pagora.read(request.json.preview_text)
        except (ValueError, requests.RequestException):
            result = {'status': 'error'}
        response = APIPacker.pack(result)
        response['Cache-Control'] = 'no-store, private'
        return response
