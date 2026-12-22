from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from caixa.models import SessaoCaixa
from caixa.services import abrir_sessao, registrar_recebimento
from compras.models import PedidoCompra
from compras.services import confirmar_pedido, criar_rascunho, receber_pedido
from estoque.models import Categoria, Fornecedor, Produto
from financeiro.models import (
    AporteFinanceiro,
    ContaPagar,
    DepositoCartao,
    EstornoFinanceiro,
    PagamentoContaPagar,
    RecebimentoPixFinanceiro,
    RecebivelCartao,
    TransferenciaFinanceira,
)
from financeiro.services import (
    calcular_saldo,
    criar_conta_financeira,
    criar_conta_pagar,
    registrar_aporte,
)
from vendas.services import registrar_venda

User = get_user_model()
CUTOVER = date(2026, 11, 6)
NOVEMBER_OPERATION_TIME = datetime(2026, 11, 15, 15, tzinfo=UTC)


class FinanceViewTests(TestCase):
    def setUp(self):
        self.enterContext(patch('django.utils.timezone.now', return_value=NOVEMBER_OPERATION_TIME))
        self.manager = User.objects.create_user(
            username='gerente-view-financeiro', password='senha', cargo='G',
        )
        self.seller = User.objects.create_user(
            username='vendedor-view-financeiro', password='senha', cargo='V',
        )
        self.account = criar_conta_financeira(
            actor=self.manager,
            name='Conta da interface',
            initial_balance='500.00',
            cutover_date=CUTOVER,
            reason='Conta para teste da interface',
            idempotency_key='conta-interface',
        ).conta

    @override_settings(REGISTRO_CARTAO_TON=True)
    def test_conferencia_deposito_com_taxa_real_diferente_da_prevista(self):
        self.client.force_login(self.manager)
        card = self.create_payment('CARTAO_CREDITO', amount='100.00', card_terms={
            'bandeira_cartao': 'mastercard', 'parcelas_cartao': '3', 'politica_cartao': 'repasse',
        })
        receivable = RecebivelCartao.objects.get(pagamento_origem=card)
        url = reverse('financeiro:cartao_liquidacao')
        for page in (url, reverse('financeiro:painel')):
            response = self.client.get(page)
            self.assertContains(response, 'Bruto original R$ 112,66')
            self.assertContains(response, 'Taxa prevista 11,24% · R$ 12,66')
            self.assertContains(response, 'Líquido previsto na venda R$ 100,00')
        payload = {
            'recebiveis': [receivable.pk], f'taxa_{receivable.pk}': '12,00',
            'conta_id': self.account.pk, 'data_deposito': '2026-11-15',
            'referencia_operadora': 'QA-EXTRATO', 'motivo': 'Conferido no extrato',
            'chave_idempotencia': 'qa-deposito', 'valor_no_extrato': '100,66',
        }
        for change in ({'valor_no_extrato': ''}, {'valor_no_extrato': '100,00'},
                       {'data_deposito': '2026-11-16'}, {'data_deposito': '2026-11-14'}):
            self.assertEqual(self.client.post(url, {**payload, **change}).status_code, 400)
        self.assertFalse(DepositoCartao.objects.exists())
        self.assertEqual(calcular_saldo(self.account), Decimal('500.00'))
        for _ in range(2):
            self.assertEqual(self.client.post(url, payload).status_code, 302)
        self.assertEqual(DepositoCartao.objects.get().valor_liquido, Decimal('100.66'))
        self.assertEqual(calcular_saldo(self.account), Decimal('600.66'))
        card.refresh_from_db()
        self.assertEqual(card.cotacao_cartao['taxa_estimada'], '12.66')

    @override_settings(REGISTRO_CARTAO_TON=True)
    def test_previsao_unica_para_parceladas_sem_credito_automatico(self):
        self.client.force_login(self.manager)
        for quantidade in (1, 2, 3, 4):
            pagamento = self.create_payment('CARTAO_CREDITO', key=f'prazo-{quantidade}', card_terms={
                'bandeira_cartao': 'mastercard', 'parcelas_cartao': str(quantidade), 'politica_cartao': 'repasse',
            })
            recebivel = RecebivelCartao.objects.get(pagamento_origem=pagamento)
            self.assertEqual(recebivel.data_prevista_deposito, date(2026, 12, 15) if quantidade > 1 else None)

        for rota in ('financeiro:painel', 'financeiro:cartao_liquidacao'):
            self.assertContains(self.client.get(reverse(rota)), 'Depósito único previsto para 15/12/2026', count=3)
        with patch('django.utils.timezone.now', return_value=datetime(2026, 12, 16, 15, tzinfo=UTC)):
            self.assertEqual(RecebivelCartao.objects.count(), 4)
            self.assertFalse(DepositoCartao.objects.exists())
            self.assertEqual(calcular_saldo(self.account), Decimal('500.00'))

    @override_settings(REGISTRO_CARTAO_TON=True)
    def test_alerta_parcelado_dura_do_trigesimo_dia_ate_a_liquidacao(self):
        from datetime import timedelta

        from financeiro.queries import cobrancas_parceladas_a_conferir

        card = self.create_payment('CARTAO_CREDITO', amount='100.00', card_terms={
            'bandeira_cartao': 'mastercard', 'parcelas_cartao': '3', 'politica_cartao': 'repasse',
        })
        item = RecebivelCartao.objects.get(pagamento_origem=card)
        hoje = NOVEMBER_OPERATION_TIME.date()
        item.data_aprovacao = hoje - timedelta(days=30)
        item.save(update_fields=['data_aprovacao'])
        self.assertFalse(cobrancas_parceladas_a_conferir(hoje - timedelta(days=1)).exists())
        self.assertEqual(list(cobrancas_parceladas_a_conferir(hoje + timedelta(days=1))), [item])
        self.client.force_login(self.manager)
        destino = reverse('financeiro:cartao_liquidacao')
        link = destino + f'#cobranca-{item.pk}'
        for rota in ('home', 'financeiro:painel'):
            resposta = self.client.get(reverse(rota))
            self.assertContains(resposta, link)
            self.assertContains(resposta, reverse('vendas:venda_detalhe', args=[card.recebimento.venda_id]))
        self.assertContains(self.client.get(destino), f'id="cobranca-{item.pk}"')
        self.assertEqual(calcular_saldo(self.account), Decimal('500.00'))
        self.assertEqual(self.client.post(destino, {
            'recebiveis': [item.pk], f'taxa_{item.pk}': '12,66', 'conta_id': self.account.pk,
            'data_deposito': hoje.isoformat(), 'referencia_operadora': 'deposito-teste',
            'motivo': 'Conferido no extrato', 'chave_idempotencia': 'alerta-qa', 'valor_no_extrato': '100,00',
        }).status_code, 302)
        self.assertNotContains(self.client.get(reverse('home')), link)
        self.assertFalse(cobrancas_parceladas_a_conferir().exists())

    def create_payment(self, form, amount='50.00', key='venda-view-recebimento', card_terms=None):
        session = SessaoCaixa.objects.filter(aberta=True).first()
        if session is None:
            session = abrir_sessao(
                actor=self.manager,
                fundo_inicial='0.00',
                motivo='Sessão para recebimento da interface',
                idempotency_key=f'sessao-{key}',
            ).sessao
        category = Categoria.objects.create(titulo=f'Categoria {key}')
        product = Produto.objects.create(
            nome=f'Produto {key}',
            categoria=category,
            quantidade='5.00',
            preco_compra='10.00',
            preco_venda=amount,
        )
        sale = registrar_venda(
            actor=self.manager,
            product_ids=[str(product.pk)],
            quantities=['1.00'],
            payment_method='CARTAO' if card_terms else form,
            idempotency_key=key,
        ).sale
        receipt = registrar_recebimento(
            actor=self.manager,
            sessao=session,
            venda=sale,
            pagamentos=[{'forma': form, 'valor_aplicado': amount, **(card_terms or {})}],
            motivo='Recebimento para teste da interface',
            idempotency_key=f'recebimento-{key}',
        ).recebimento
        return receipt.pagamentos.get(forma='CARTAO' if card_terms else form)

    def test_manager_can_render_finance_panel_and_account_detail(self):
        """Given gerente; When abre Financeiro; Then vê saldo e histórico."""
        self.client.force_login(self.manager)

        panel = self.client.get(reverse('financeiro:painel'))
        detail = self.client.get(
            reverse('financeiro:conta_detalhe', args=(self.account.pk,)),
        )

        self.assertEqual(panel.status_code, 200)
        self.assertContains(panel, 'Saldo disponível')
        self.assertContains(panel, 'Receita operacional')
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'Conta da interface')

    def test_vendor_direct_posts_to_all_financial_actions_are_forbidden(self):
        """Given vendedor; When forja POST; Then todas as escritas retornam 403."""
        self.client.force_login(self.seller)
        source_aporte = registrar_aporte(
            actor=self.manager,
            account=self.account,
            amount='20.00',
            movement_date=CUTOVER,
            reason='Lançamento para testar bloqueio',
            idempotency_key='aporte-source-vendedor',
        ).aporte
        common = {
            'motivo': 'Tentativa de acesso direto',
            'data_movimento': '2026-11-06',
            'chave_idempotencia': 'vendedor-direct-post',
        }

        responses = [
            self.client.post(
                reverse('financeiro:conta_nova'),
                {
                    **common,
                    'nome': 'Conta indevida',
                    'saldo_inicial': '100.00',
                    'data_corte_financeiro': '2026-11-06',
                },
            ),
            self.client.post(
                reverse('financeiro:aporte'),
                {**common, 'conta_id': self.account.pk, 'valor': '10.00'},
            ),
            self.client.post(
                reverse('financeiro:transferencia'),
                {
                    **common,
                    'origem_id': self.account.pk,
                    'destino_id': self.account.pk,
                    'valor': '10.00',
                },
            ),
            self.client.post(
                reverse('financeiro:estorno', args=(source_aporte.lancamento_id,)),
                {
                    **common,
                    'data_movimento': '2026-11-06',
                    'motivo': 'Estorno indevido',
                },
            ),
            self.client.post(
                reverse('financeiro:pix_confirmacao'),
                {**common, 'pix_id': 1, 'conta_id': self.account.pk},
            ),
            self.client.post(
                reverse('financeiro:cartao_liquidacao'),
                {
                    **common,
                    'recebiveis': ['1'],
                    'taxa_1': '0,00',
                    'conta_id': self.account.pk,
                    'referencia_operadora': 'VENDEDOR',
                },
            ),
        ]

        self.assertTrue(all(response.status_code == 403 for response in responses))

    def test_manager_can_create_and_operate_movements_from_interface(self):
        """Given gerente; When usa os POSTs; Then as operações aparecem no saldo."""
        self.client.force_login(self.manager)
        target = criar_conta_financeira(
            actor=self.manager,
            name='Conta destino da interface',
            initial_balance='100.00',
            cutover_date=CUTOVER,
            reason='Conta destino para teste',
            idempotency_key='conta-destino-interface',
        ).conta

        aporte_response = self.client.post(
            reverse('financeiro:aporte'),
            {
                'conta_id': self.account.pk,
                'valor': '80.00',
                'data_movimento': '2026-11-06',
                'motivo': 'Aporte via interface',
                'chave_idempotencia': 'aporte-interface',
            },
        )
        transfer_response = self.client.post(
            reverse('financeiro:transferencia'),
            {
                'origem_id': self.account.pk,
                'destino_id': target.pk,
                'valor': '80.00',
                'data_movimento': '2026-11-06',
                'motivo': 'Transferência via interface',
                'chave_idempotencia': 'transferencia-interface',
            },
        )

        aporte = AporteFinanceiro.objects.get(chave_idempotencia='aporte-interface')
        estorno_response = self.client.post(
            reverse('financeiro:estorno', args=(aporte.lancamento_id,)),
            {
                'data_movimento': '2026-11-06',
                'motivo': 'Estorno via interface',
                'chave_idempotencia': 'estorno-interface',
            },
        )

        self.assertEqual(aporte_response.status_code, 302)
        self.assertEqual(transfer_response.status_code, 302)
        self.assertEqual(estorno_response.status_code, 302)
        self.assertEqual(TransferenciaFinanceira.objects.count(), 1)
        self.assertEqual(EstornoFinanceiro.objects.count(), 1)
        self.assertEqual(calcular_saldo(self.account), Decimal('420.00'))

    def test_manager_can_confirm_pix_and_liquidate_card_from_interface(self):
        """Given gerente; When usa os recebimentos; Then cria os vínculos financeiros."""
        self.client.force_login(self.manager)
        pix = self.create_payment('PIX', amount='50.00', key='venda-view-pix')
        pix_response = self.client.post(
            reverse('financeiro:pix_confirmacao'),
            {
                'pix_id': pix.pk,
                'conta_id': self.account.pk,
                'data_confirmacao': '2026-11-06',
                'motivo': 'Pix confirmado pela interface',
                'chave_idempotencia': 'pix-view-interface',
            },
        )
        card = self.create_payment('CARTAO', amount='100.00', key='venda-view-card')
        receivable = RecebivelCartao.objects.get(pagamento_origem=card)
        other_card = self.create_payment('CARTAO', amount='30.00', key='venda-view-card-other')
        other = RecebivelCartao.objects.get(pagamento_origem=other_card)
        card_page = self.client.get(reverse('financeiro:cartao_liquidacao'))
        self.assertContains(card_page, f'name="taxa_{receivable.pk}"')
        self.assertContains(card_page, 'Taxa (R$)')
        self.assertContains(card_page, 'Total líquido')
        url = reverse('financeiro:cartao_liquidacao')
        form = {
            'recebiveis': [receivable.pk],
            f'taxa_{receivable.pk}': '3,00',
            f'taxa_{other.pk}': '999,00',
            'conta_id': self.account.pk,
            'data_deposito': '2026-11-06',
            'referencia_operadora': 'ADQ-VIEW',
            'motivo': 'Cartão liquidado pela interface',
            'chave_idempotencia': 'cartao-view-interface',
        }
        invalid = self.client.post(url, {**form, f'taxa_{receivable.pk}': '101,00'})
        self.assertContains(invalid, 'A taxa não pode superar o saldo da parcela.', status_code=400)
        self.assertContains(invalid, 'value="101,00"', status_code=400)
        self.assertTrue(invalid.context['parcelas_cartao'][0]['selecionada'])
        self.assertFalse(DepositoCartao.objects.exists())
        card_response = self.client.post(url, form)
        self.assertEqual(self.client.post(url, form).status_code, 302)

        self.assertEqual(pix_response.status_code, 302)
        self.assertEqual(card_response.status_code, 302)
        self.assertEqual(RecebimentoPixFinanceiro.objects.count(), 1)
        self.assertEqual(DepositoCartao.objects.count(), 1)
        self.assertEqual(calcular_saldo(self.account), Decimal('647.00'))
        self.assertEqual(
            DepositoCartao.objects.values_list('valor_bruto', 'taxas', 'valor_liquido').get(),
            (Decimal('100.00'), Decimal('3.00'), Decimal('97.00')),
        )
        self.assertTrue(RecebivelCartao.objects.filter(pk=other.pk, liquidacao__isnull=True).exists())


class ContaPagarViewTests(TestCase):
    def setUp(self):
        self.enterContext(patch('django.utils.timezone.now', return_value=NOVEMBER_OPERATION_TIME))
        self.manager = User.objects.create_user(
            username='gerente-view-contas-pagar', password='senha', cargo='G',
        )
        self.seller = User.objects.create_user(
            username='vendedor-view-contas-pagar', password='senha', cargo='V',
        )
        self.account = criar_conta_financeira(
            actor=self.manager,
            name='Conta view contas a pagar',
            initial_balance='500.00',
            cutover_date=date(2026, 11, 6),
            reason='Conta para interface contas a pagar',
            idempotency_key='conta-view-contas-pagar',
        ).conta

    def test_cancel_open_payable_keeps_audited_history_without_changing_balance(self):
        payable = criar_conta_pagar(
            actor=self.manager, description='DAS duplicado', category='Imposto',
            amount='82.05', due_date=date(2026, 11, 14),
            reason='Cadastro duplicado', idempotency_key='das-duplicado',
        ).conta
        url = reverse('financeiro:conta_pagar_cancelar', args=[payable.pk])
        payload = {'motivo': 'Guia já cadastrada', 'chave_idempotencia': 'cancelar-das'}
        self.client.force_login(self.seller)
        self.assertEqual(self.client.post(url, payload).status_code, 403)
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(url), 'Cancelar conta a pagar')
        self.assertEqual(self.client.post(url, {**payload, 'motivo': ''}).status_code, 400)
        for _ in range(2):
            self.assertRedirects(self.client.post(url, payload), reverse('financeiro:painel'))
        payable.refresh_from_db()
        self.assertEqual(payable.situacao, ContaPagar.Situacao.CANCELADA)
        self.assertEqual(payable.cancelamento.auditoria.motivo, payload['motivo'])
        self.assertEqual(calcular_saldo(self.account), Decimal('500.00'))
        payment = self.client.post(reverse('financeiro:conta_pagar_pagamento', args=[payable.pk]), {
            'conta_id': self.account.pk, 'valor': '82,05', 'data_pagamento': '2026-11-15',
            'motivo': 'Pagamento indevido', 'chave_idempotencia': 'pagar-das-cancelado',
        })
        self.assertContains(payment, 'Essa conta a pagar foi cancelada.', status_code=400)
        self.assertFalse(payable.pagamentos.exists())
        panel = self.client.get(reverse('financeiro:painel'))
        self.assertNotIn(payable, panel.context['contas_pagar_vencidas'])
        self.assertIn(payable, panel.context['contas_pagar_canceladas'])

    @patch('financeiro.views.mes_pendente', return_value=None)
    def test_recurring_payable_reviews_twelve_dates_and_confirms_once(self, _pending):
        self.client.force_login(self.manager)
        url = reverse('financeiro:conta_pagar_nova')
        category = self.client.post(reverse('financeiro:categoria_conta_nova'), {
            'nome': 'Imposto',
            'chave_idempotencia': 'categoria-imposto-interface',
        })
        self.assertEqual(category.status_code, 201)
        self.assertContains(self.client.get(url), '<option value="Imposto">Imposto</option>', html=True)
        payload = {
            'descricao': 'Aluguel da loja',
            'categoria': 'Aluguel',
            'valor': '1.000,00',
            'data_vencimento': '2026-12-31',
            'fim_contrato': '2027-11-30',
            'frequencia': 'mensal',
            'motivo': 'Contrato de 12 meses',
            'chave_idempotencia': 'aluguel-interface-12-meses',
        }
        preview = self.client.post(url, payload)
        self.assertContains(preview, '28/02/2027')
        self.assertFalse(ContaPagar.objects.exists())
        confirm = {
            **payload, 'operacao': 'confirmar_recorrencia',
            'assinatura_recorrencia': preview.context['assinatura_recorrencia'],
        }
        self.assertContains(self.client.post(url, {**confirm, 'valor': '10,00'}), 'Os dados mudaram', status_code=400)
        for _ in range(2):
            self.assertRedirects(self.client.post(url, confirm), reverse('financeiro:painel'))
        accounts = ContaPagar.objects.filter(valor=Decimal('1000.00')).order_by('data_vencimento')
        self.assertEqual(accounts.count(), 12)
        registrar_aporte(
            actor=self.manager, account=self.account, amount='500.00',
            movement_date='2026-12-01', reason='Cobrir aluguel', idempotency_key='aporte-para-aluguel',
        )
        payment = self.client.post(reverse('financeiro:conta_pagar_pagamento', args=[accounts[0].pk]), {
            'conta_id': self.account.pk, 'valor': '1.000,00', 'data_pagamento': '2026-12-31',
            'motivo': 'Aluguel de dezembro', 'chave_idempotencia': 'pagar-aluguel-dezembro',
        })
        self.assertEqual(payment.status_code, 302)
        self.assertEqual(accounts.filter(situacao=ContaPagar.Situacao.PAGA).count(), 1)
        self.assertEqual(accounts.filter(situacao=ContaPagar.Situacao.ABERTA).count(), 11)

    def _create_purchase(self):
        category = Categoria.objects.create(titulo='Categoria compra view')
        supplier = Fornecedor.objects.create(
            nome='Fornecedor view contas a pagar',
            documento=None,
            responsavel=self.manager,
            chave_idempotencia='fornecedor-view-contas-pagar',
            assinatura='assinatura-fornecedor-view-contas-pagar',
        )
        product = Produto.objects.create(
            nome='Produto view contas a pagar',
            categoria=category,
            quantidade='1.00',
            preco_compra='12.34',
            preco_venda='20.00',
        )
        draft = criar_rascunho(
            actor=self.manager,
            fornecedor_id=supplier.pk,
            lines=[{
                'produto_id': product.pk,
                'quantidade': '2.00',
                'custo_unitario': '12.34',
            }],
            observation='Compra para tela financeira',
            reason='Criar compra para tela financeira',
            idempotency_key='pedido-view-contas-pagar-rascunho',
        ).pedido
        order = confirmar_pedido(
            actor=self.manager,
            pedido_id=draft.pk,
            reason='Confirmar compra para tela financeira',
            idempotency_key='pedido-view-contas-pagar-confirmacao',
        ).pedido
        item = order.itens.get()
        receber_pedido(
            actor=self.manager,
            pedido_id=order.pk,
            lines=[{'item_id': item.pk, 'quantidade': '2.00'}],
            referencia_documental='NF-VIEW-CONTAS-PAGAR',
            reason='Receber compra para tela financeira',
            idempotency_key='recebimento-view-contas-pagar',
        )
        order.refresh_from_db()
        self.assertEqual(order.estado, PedidoCompra.Estado.RECEBIDO)
        return order

    def test_panel_lists_open_overdue_and_paid_payables(self):
        """Given obrigações; When abre painel; Then exibe os três estados."""
        open_payable = criar_conta_pagar(
            actor=self.manager,
            description='Despesa aberta na interface',
            category='Operacional',
            amount='50.00',
            due_date=date(2026, 11, 20),
            reason='Criar aberta na interface',
            idempotency_key='despesa-view-aberta',
        ).conta
        criar_conta_pagar(
            actor=self.manager,
            description='Despesa vencida na interface',
            category='Operacional',
            amount='60.00',
            due_date=date(2026, 11, 5),
            reason='Criar vencida na interface',
            idempotency_key='despesa-view-vencida',
        )
        paid = criar_conta_pagar(
            actor=self.manager,
            description='Despesa paga na interface',
            category='Operacional',
            amount='70.00',
            due_date=date(2026, 11, 6),
            reason='Criar paga na interface',
            idempotency_key='despesa-view-paga',
        ).conta
        self.client.force_login(self.manager)
        self.client.post(
            reverse('financeiro:conta_pagar_pagamento', args=(paid.pk,)),
            {
                'conta_id': self.account.pk,
                'valor': '70.00',
                'data_pagamento': '2026-11-06',
                'motivo': 'Pagar na interface',
                'chave_idempotencia': 'pagamento-view-paga',
            },
        )

        response = self.client.get(reverse('financeiro:painel'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Contas a pagar')
        self.assertContains(response, open_payable.descricao)
        self.assertContains(response, 'Despesa vencida na interface')
        self.assertContains(response, 'Despesa paga na interface')

    def test_manager_can_create_purchase_payable_pay_and_reverse_from_interface(self):
        """Given compra recebida; When opera na tela; Then mantém vínculos e saldo."""
        order = self._create_purchase()
        self.client.force_login(self.manager)
        create_response = self.client.post(
            reverse('financeiro:conta_pagar_compra'),
            {
                'pedido_id': order.pk,
                'valor': '24.68',
                'data_vencimento': '2026-11-20',
                'motivo': 'Confirmar compra pela interface',
                'chave_idempotencia': 'obrigacao-view-compra',
            },
        )
        payable = ContaPagar.objects.get(origem_pedido=order)
        payment_response = self.client.post(
            reverse('financeiro:conta_pagar_pagamento', args=(payable.pk,)),
            {
                'conta_id': self.account.pk,
                'valor': '24.68',
                'data_pagamento': '2026-11-06',
                'motivo': 'Pagar compra pela interface',
                'chave_idempotencia': 'pagamento-view-compra',
            },
        )
        payment = PagamentoContaPagar.objects.get(conta_pagar=payable)
        reversal_response = self.client.post(
            reverse('financeiro:conta_pagar_estorno', args=(payment.pk,)),
            {
                'data_movimento': '2026-11-06',
                'motivo': 'Estornar pagamento pela interface',
                'chave_idempotencia': 'estorno-view-compra',
            },
        )
        payable.refresh_from_db()
        self.assertEqual(create_response.status_code, 302)
        self.assertEqual(payment_response.status_code, 302)
        self.assertEqual(reversal_response.status_code, 302)
        self.assertEqual(payable.situacao, ContaPagar.Situacao.ABERTA)
        self.assertEqual(calcular_saldo(self.account), Decimal('500.00'))

    def test_manager_can_pay_using_grouped_brazilian_currency(self):
        self.client.force_login(self.manager)
        for raw, value in (("3.000,00", Decimal("3000.00")), ("30.000,00", Decimal("30000.00"))):
            with self.subTest(raw=raw):
                payable = criar_conta_pagar(
                    actor=self.manager,
                    description='Despesa com milhares',
                    category='Operacional',
                    amount=value,
                    due_date=date(2026, 11, 23),
                    reason='Criar despesa',
                    idempotency_key=f'despesa-moeda-{value}',
                ).conta
                url = reverse('financeiro:conta_pagar_pagamento', args=(payable.pk,))
                form = self.client.get(url)
                data = {
                    'conta_id': self.account.pk,
                    'valor': raw,
                    'data_pagamento': '2026-11-12',
                    'motivo': 'Pagamento antecipado',
                    'chave_idempotencia': f'pagamento-moeda-{value}',
                }
                response = self.client.post(url, data)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(PagamentoContaPagar.objects.get(conta_pagar=payable).valor, value)
                self.assertContains(form, f'value="{raw}"')
                self.assertContains(form, f'R$ {raw}')

    def test_manager_can_pay_reopened_payable_and_see_two_payment_movements(self):
        """Given estorno; When paga novamente; Then tela mantém os dois históricos."""
        payable = criar_conta_pagar(
            actor=self.manager,
            description='Despesa reaberta na interface',
            category='Operacional',
            amount='120.00',
            due_date=date(2026, 11, 6),
            reason='Criar despesa reaberta na interface',
            idempotency_key='despesa-view-reaberta',
        ).conta
        self.client.force_login(self.manager)
        first_response = self.client.post(
            reverse('financeiro:conta_pagar_pagamento', args=(payable.pk,)),
            {
                'conta_id': self.account.pk,
                'valor': '120.00',
                'data_pagamento': '2026-11-06',
                'motivo': 'Primeiro pagamento pela interface',
                'chave_idempotencia': 'pagamento-view-reaberta-1',
            },
        )
        first = PagamentoContaPagar.objects.get(conta_pagar=payable)
        reversal_response = self.client.post(
            reverse('financeiro:conta_pagar_estorno', args=(first.pk,)),
            {
                'data_movimento': '2026-11-06',
                'motivo': 'Estornar para reabrir na interface',
                'chave_idempotencia': 'estorno-view-reaberta-1',
            },
        )
        panel_after_reversal = self.client.get(reverse('financeiro:painel'))
        second_response = self.client.post(
            reverse('financeiro:conta_pagar_pagamento', args=(payable.pk,)),
            {
                'conta_id': self.account.pk,
                'valor': '120.00',
                'data_pagamento': '2026-11-06',
                'motivo': 'Segundo pagamento pela interface',
                'chave_idempotencia': 'pagamento-view-reaberta-2',
            },
        )
        detail_response = self.client.get(
            reverse('financeiro:conta_detalhe', args=(self.account.pk,)),
        )

        self.assertEqual(first_response.status_code, 302)
        self.assertEqual(reversal_response.status_code, 302)
        self.assertEqual(second_response.status_code, 302)
        self.assertContains(
            panel_after_reversal,
            reverse('financeiro:conta_pagar_pagamento', args=(payable.pk,)),
        )
        self.assertContains(detail_response, 'Pagamento de conta a pagar', count=2)
        self.assertEqual(PagamentoContaPagar.objects.filter(
            conta_pagar=payable,
        ).count(), 2)
        self.assertEqual(calcular_saldo(self.account), Decimal('380.00'))

    def test_vendor_direct_posts_to_payable_actions_are_forbidden(self):
        """Given vendedor; When forja POST; Then as escritas retornam 403."""
        payable = criar_conta_pagar(
            actor=self.manager,
            description='Despesa protegida',
            category='Operacional',
            amount='120.00',
            due_date=date(2026, 11, 6),
            reason='Criar despesa protegida',
            idempotency_key='despesa-view-protegida',
        ).conta
        self.client.force_login(self.seller)
        response = self.client.post(
            reverse('financeiro:conta_pagar_nova'),
            {
                'descricao': 'Despesa indevida',
                'categoria': 'Operacional',
                'valor': '10.00',
                'data_vencimento': '2026-11-06',
                'motivo': 'Tentativa de vendedor',
                'chave_idempotencia': 'despesa-view-vendedor',
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(ContaPagar.objects.count(), 1)
        self.assertEqual(payable.situacao, ContaPagar.Situacao.ABERTA)
