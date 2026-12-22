import json
from types import SimpleNamespace

from django.test import RequestFactory, SimpleTestCase, override_settings

from vendas.views import simular_cartao


class SimuladorCartaoTests(SimpleTestCase):
    def post(self, *, cargo='V', parcelas='3'):
        request = RequestFactory().post('/vendas/simular-cartao/', {
            'valor': '100,00', 'bandeira': 'mastercard', 'modalidade': 'credito',
            'parcelas': parcelas, 'politica': 'repasse',
        })
        request.user = SimpleNamespace(
            is_authenticated=True, is_active=True, is_superuser=False, cargo=cargo,
        )
        return simular_cartao(request)

    @override_settings(SIMULADOR_CARTAO_TON=False, REGISTRO_CARTAO_TON=False)
    def test_simulador_desligado_por_configuracao(self):
        self.assertEqual(self.post().status_code, 404)

    @override_settings(SIMULADOR_CARTAO_TON=False, REGISTRO_CARTAO_TON=True)
    def test_previa_disponivel_no_caixa_com_simulador_avulso_desligado(self):
        response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)['bruto'], '112.66')
        self.assertEqual(self.post(cargo='X').status_code, 403)

    @override_settings(SIMULADOR_CARTAO_TON=True)
    def test_simulador_usa_calculo_oficial_sem_acessar_banco(self):
        response = self.post()
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(payload['bruto'], '112.66')
        self.assertEqual(payload['liquido_estimado'], '100.00')
        self.assertEqual(payload['parcelas'], ['37.56', '37.55', '37.55'])
        self.assertEqual(self.post(parcelas='5').status_code, 400)
        self.assertEqual(self.post(cargo='X').status_code, 403)
