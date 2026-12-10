import json

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase

from financeiro.categoria_endpoints import cadastrar_categoria_conta_pagar
from financeiro.categoria_models import CategoriaContaPagar
from financeiro.categoria_services import criar_categoria_conta_pagar
from financeiro.models import ContaPagar, EventoAuditoriaFinanceiro

User = get_user_model()


class CategoriasContasPagarTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user(username='categoria-gerente', cargo='G')
        self.seller = User.objects.create_user(username='categoria-vendedor', cargo='V')

    def test_service_casefold_deduplicates_and_audits(self):
        first = criar_categoria_conta_pagar(
            actor=self.manager,
            name=' Operacional ',
            reason='Criar categoria',
            idempotency_key='categoria-1',
        )
        second = criar_categoria_conta_pagar(
            actor=self.manager,
            name='operacional',
            reason='Criar categoria repetida',
            idempotency_key='categoria-2',
        )
        self.assertTrue(first.created)
        self.assertFalse(second.created)
        self.assertEqual(first.categoria.pk, second.categoria.pk)
        self.assertEqual(
            CategoriaContaPagar.objects.filter(nome_normalizado='operacional').count(),
            1,
        )
        self.assertEqual(EventoAuditoriaFinanceiro.objects.count(), 2)

    def test_endpoint_rejects_non_manager(self):
        request = RequestFactory().post(
            '/financeiro/categorias-pagar/nova/',
            data=json.dumps({'nome': 'Operacional', 'chave_idempotencia': 'x'}),
            content_type='application/json',
        )
        request.user = self.seller
        response = cadastrar_categoria_conta_pagar(request)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            CategoriaContaPagar.objects.filter(nome_normalizado='operacional').count(),
            0,
        )

    def test_legacy_payable_text_is_not_rewritten(self):
        ContaPagar.objects.create(
            descricao='Histórica', categoria='  Operacional  ', valor='10.00',
            data_vencimento='2026-12-01', responsavel=self.manager,
            motivo='legado', chave_idempotencia='legacy-payable', assinatura='legacy',
        )
        # Seeding belongs to migration; this verifies the catalog can represent
        # the same value without changing the historical snapshot.
        result = criar_categoria_conta_pagar(
            actor=self.manager,
            name='Operacional',
            reason='Catalogar legado',
            idempotency_key='categoria-legacy',
        )
        self.assertEqual(result.categoria.nome, 'Operacional')
        self.assertEqual(ContaPagar.objects.get().categoria, '  Operacional  ')
