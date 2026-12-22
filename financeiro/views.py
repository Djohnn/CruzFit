from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import OperationalError
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import number_format
from django.views.decorators.http import require_http_methods

from .categoria_models import CategoriaContaPagar
from .fechamento import AvisoFechamento, aviso_fechamento, mes_pendente
from .models import (
    ConferenciaRestituicaoCartao,
    ContaFinanceira,
    ContaPagar,
    FechamentoMensal,
    LancamentoFinanceiro,
    PagamentoContaPagar,
)
from .queries import (
    cobrancas_parceladas_a_conferir,
    historico_conta,
    listar_contas,
    pix_pendentes,
    pix_trocas_pendentes,
    recebiveis_cartao_pendentes,
    receita_operacional_consolidada,
    saldo_consolidado,
)
from .services import (
    FinanceOperationError,
    calcular_saldo,
    cancelar_conta_pagar,
    confirmar_fechamento_mensal,
    confirmar_pix,
    confirmar_restituicao_cartao,
    criar_conta_financeira,
    criar_conta_pagar,
    criar_conta_pagar_de_compra,
    criar_contas_pagar_recorrentes,
    estornar_lancamento,
    estornar_pagamento_conta_pagar,
    liquidar_cartao,
    listar_contas_pagar,
    listar_pedidos_elegiveis_conta_pagar,
    pagar_conta_pagar,
    periodo_mensal,
    preview_contas_pagar_recorrentes,
    previsualizar_fechamento,
    reabrir_fechamento_mensal,
    registrar_aporte,
    transferir_entre_contas,
)


def gerente_required(view):
    @login_required(login_url='login')
    @wraps(view)
    def wrapped(request: HttpRequest, *args, **kwargs):
        user = request.user
        if not (
            user.is_active
            and (user.is_superuser or getattr(user, 'cargo', '') == 'G')
        ):
            return HttpResponseForbidden(
                'Apenas o gerente ativo pode operar o Financeiro.',
            )
        return view(request, *args, **kwargs)

    return wrapped


def requer_fechamento_em_dia(view):
    @wraps(view)
    def wrapped(request: HttpRequest, *args, **kwargs):
        if request.method == 'POST':
            pendente = mes_pendente(timezone.localdate())
            if pendente:
                return render(request, 'financeiro/fechamento_pendente.html', {
                    'aviso_mensal': AvisoFechamento(pendente, pendente=True),
                }, status=400)
        return view(request, *args, **kwargs)

    return wrapped


def _account_or_404(pk: int) -> ContaFinanceira:
    try:
        return ContaFinanceira.objects.get(pk=pk)
    except ContaFinanceira.DoesNotExist as error:
        raise Http404('Conta financeira não encontrada.') from error


def _ledger_or_404(pk: int) -> LancamentoFinanceiro:
    try:
        return LancamentoFinanceiro.objects.select_related('conta').get(pk=pk)
    except LancamentoFinanceiro.DoesNotExist as error:
        raise Http404('Lançamento financeiro não encontrado.') from error


def _payable_or_404(pk: int) -> ContaPagar:
    try:
        return ContaPagar.objects.select_related('origem_pedido').get(pk=pk)
    except ContaPagar.DoesNotExist as error:
        raise Http404('Conta a pagar não encontrada.') from error


def _payable_payment_or_404(pk: int) -> PagamentoContaPagar:
    try:
        return PagamentoContaPagar.objects.select_related(
            'conta_pagar', 'conta', 'lancamento',
        ).get(pk=pk)
    except PagamentoContaPagar.DoesNotExist as error:
        raise Http404('Pagamento de conta a pagar não encontrado.') from error


def _base_context(request: HttpRequest) -> dict[str, object]:
    return {
        'contas': ContaFinanceira.objects.filter(ativo=True).order_by('nome', 'pk'),
        'pix_pendentes': pix_pendentes(),
        'pix_trocas_pendentes': pix_trocas_pendentes(),
        'recebiveis_cartao': recebiveis_cartao_pendentes(),
        'today': date.today().isoformat(),
        'chave_idempotencia': request.POST.get('chave_idempotencia') or uuid.uuid4().hex,
    }


@gerente_required
@require_http_methods(['GET'])
def painel(request: HttpRequest) -> HttpResponse:
    payables = listar_contas_pagar(as_of=date.today())
    return render(request, 'financeiro/painel.html', {
        'conferir_cartao': settings.REGISTRO_CARTAO_TON,
        'restituicoes_cartao': ConferenciaRestituicaoCartao.objects.filter(estorno__isnull=True, saida_alternativa__isnull=True).select_related('recebivel__pagamento_origem__recebimento') if settings.REGISTRO_CARTAO_TON else [],
        'contas_saida': ContaFinanceira.objects.filter(ativo=True) if settings.REGISTRO_CARTAO_TON else [],
        'contas_resumo': listar_contas(),
        'aviso_mensal': aviso_fechamento(),
        'alertas_deposito': cobrancas_parceladas_a_conferir(),
        'saldo_consolidado': saldo_consolidado(),
        'receita_operacional': receita_operacional_consolidada(),
        'pix_pendentes': pix_pendentes(),
        'pix_trocas_pendentes': pix_trocas_pendentes(),
        'recebiveis_cartao': recebiveis_cartao_pendentes(),
        'contas_pagar_abertas': payables['abertas'],
        'contas_pagar_vencidas': payables['vencidas'],
        'contas_pagar_pagas': payables['pagas'],
        'contas_pagar_canceladas': payables['canceladas'],
        'pedidos_contas_pagar': listar_pedidos_elegiveis_conta_pagar(),
    })


@gerente_required
@require_http_methods(['GET', 'POST'])
@requer_fechamento_em_dia
def conta_pagar_cancelar(request: HttpRequest, pk: int) -> HttpResponse:
    payable = _payable_or_404(pk)
    context = {
        'conta': payable,
        'motivo': request.POST.get('motivo', ''),
        'chave_idempotencia': request.POST.get('chave_idempotencia', uuid.uuid4().hex),
    }
    if request.method == 'POST':
        try:
            cancelar_conta_pagar(
                actor=request.user, conta_pagar=pk, reason=context['motivo'],
                idempotency_key=context['chave_idempotencia'],
            )
        except FinanceOperationError as error:
            context['erro'] = str(error)
            return render(request, 'financeiro/conta_pagar_cancelar.html', context, status=400)
        messages.success(request, 'Conta a pagar cancelada.')
        return redirect('financeiro:painel')
    return render(request, 'financeiro/conta_pagar_cancelar.html', context)


@gerente_required
@require_http_methods(['GET', 'POST'])
def fechamento_mensal(request: HttpRequest) -> HttpResponse:
    """Prévia e confirmação do fechamento mensal para gerentes."""
    requested_month = request.POST.get('mes') or request.GET.get('mes')
    if not requested_month:
        requested_month = date.today().replace(day=1).isoformat()[:7]
    requested_margin = request.POST.get('margem') or request.GET.get('margem') or '0.00'
    try:
        preview = previsualizar_fechamento(
            month=requested_month,
            margin=requested_margin,
        )
        if request.method == 'POST':
            result = confirmar_fechamento_mensal(
                actor=request.user,
                month=requested_month,
                margin=requested_margin,
                preview_signature=request.POST.get('assinatura_previa', ''),
                reason=request.POST.get('motivo', ''),
                idempotency_key=request.POST.get('chave_idempotencia', ''),
            )
            messages.success(
                request,
                'Fechamento mensal confirmado.' if result.created
                else 'Esse fechamento mensal já estava confirmado.',
            )
            return redirect(
                f"{reverse('financeiro:fechamento_mensal')}?mes={requested_month}&margem={requested_margin}",
            )
    except FinanceOperationError as error:
        messages.error(request, str(error))
        return render(request, 'financeiro/fechamento_form.html', {
            'preview': None,
            'month_value': requested_month,
            'margin_value': requested_margin,
            'history': FechamentoMensal.objects.filter(
                mes_referencia=periodo_mensal(requested_month)[0],
            ).order_by('-versao'),
            'chave_idempotencia': request.POST.get('chave_idempotencia', uuid.uuid4().hex),
        }, status=400)

    month_date = periodo_mensal(requested_month)[0]
    return render(request, 'financeiro/fechamento_form.html', {
        'preview': preview,
        'month_value': month_date.strftime('%Y-%m'),
        'margin_value': preview.margem,
        'saldo_disponivel': sum(
            (account.saldo_final for account in preview.contas),
            Decimal('0.00'),
        ),
        'history': FechamentoMensal.objects.filter(
            mes_referencia=month_date,
        ).prefetch_related('contas__conta').order_by('-versao'),
        'chave_idempotencia': request.POST.get('chave_idempotencia', uuid.uuid4().hex),
    })


@gerente_required
@require_http_methods(['POST'])
def fechamento_reabrir(request: HttpRequest, pk: int) -> HttpResponse:
    fechamento = get_object_or_404(FechamentoMensal, pk=pk)
    try:
        result = reabrir_fechamento_mensal(
            actor=request.user,
            fechamento=fechamento,
            reason=request.POST.get('motivo', ''),
            idempotency_key=request.POST.get('chave_idempotencia', ''),
        )
    except FinanceOperationError as error:
        messages.error(request, str(error))
        return redirect(
            f"{reverse('financeiro:fechamento_mensal')}?mes={fechamento.mes_referencia:%Y-%m}",
        )
    messages.success(
        request,
        'Fechamento reaberto.' if result.created else 'Essa reabertura já estava registrada.',
    )
    return redirect(
        f"{reverse('financeiro:fechamento_mensal')}?mes={fechamento.mes_referencia:%Y-%m}",
    )


@gerente_required
@require_http_methods(['GET', 'POST'])
@requer_fechamento_em_dia
def conta_nova(request: HttpRequest) -> HttpResponse:
    context = {
        'nome': request.POST.get('nome', ''),
        'saldo_inicial': request.POST.get('saldo_inicial', ''),
        'data_corte_financeiro': request.POST.get(
            'data_corte_financeiro', date.today().isoformat(),
        ),
        'motivo': request.POST.get('motivo', ''),
        'chave_idempotencia': request.POST.get('chave_idempotencia', uuid.uuid4().hex),
    }
    if request.method == 'POST':
        try:
            result = criar_conta_financeira(
                actor=request.user,
                name=context['nome'],
                initial_balance=context['saldo_inicial'],
                cutover_date=context['data_corte_financeiro'],
                reason=context['motivo'],
                idempotency_key=context['chave_idempotencia'],
            )
        except FinanceOperationError as error:
            messages.error(request, str(error))
            return render(request, 'financeiro/conta_form.html', context, status=400)
        messages.success(
            request,
            'Conta financeira criada.' if result.created else 'A conta já estava cadastrada.',
        )
        return redirect('financeiro:conta_detalhe', pk=result.conta.pk)
    return render(request, 'financeiro/conta_form.html', context)


@gerente_required
@require_http_methods(['GET'])
def conta_detalhe(request: HttpRequest, pk: int) -> HttpResponse:
    conta = _account_or_404(pk)
    return render(request, 'financeiro/detalhe.html', {
        **_base_context(request),
        'conta': conta,
        'saldo': calcular_saldo(conta),
        'receita_operacional': conta.receita_operacional(),
        'historico': historico_conta(conta),
    })


@gerente_required
@require_http_methods(['GET', 'POST'])
@requer_fechamento_em_dia
def aporte(request: HttpRequest) -> HttpResponse:
    context = {
        **_base_context(request),
        'titulo': 'Registrar aporte',
        'acao': 'aporte',
        'conta_id': request.POST.get('conta_id', request.GET.get('conta_id', '')),
        'valor': request.POST.get('valor', ''),
        'data_movimento': request.POST.get('data_movimento', date.today().isoformat()),
        'motivo': request.POST.get('motivo', ''),
    }
    if request.method == 'POST':
        try:
            result = registrar_aporte(
                actor=request.user,
                account=context['conta_id'],
                amount=context['valor'],
                movement_date=context['data_movimento'],
                reason=context['motivo'],
                idempotency_key=context['chave_idempotencia'],
            )
        except FinanceOperationError as error:
            messages.error(request, str(error))
            return render(request, 'financeiro/movimento_form.html', context, status=400)
        messages.success(
            request,
            'Aporte registrado.' if result.created else 'Esse aporte já estava registrado.',
        )
        return redirect('financeiro:conta_detalhe', pk=result.aporte.conta_id)
    return render(request, 'financeiro/movimento_form.html', context)


@gerente_required
@require_http_methods(['GET', 'POST'])
@requer_fechamento_em_dia
def transferencia(request: HttpRequest) -> HttpResponse:
    context = {
        **_base_context(request),
        'titulo': 'Transferir entre contas',
        'acao': 'transferencia',
        'origem_id': request.POST.get('origem_id', ''),
        'destino_id': request.POST.get('destino_id', ''),
        'valor': request.POST.get('valor', ''),
        'data_movimento': request.POST.get('data_movimento', date.today().isoformat()),
        'motivo': request.POST.get('motivo', ''),
    }
    if request.method == 'POST':
        try:
            result = transferir_entre_contas(
                actor=request.user,
                source=context['origem_id'],
                target=context['destino_id'],
                amount=context['valor'],
                movement_date=context['data_movimento'],
                reason=context['motivo'],
                idempotency_key=context['chave_idempotencia'],
            )
        except FinanceOperationError as error:
            messages.error(request, str(error))
            return render(request, 'financeiro/movimento_form.html', context, status=400)
        messages.success(
            request,
            'Transferência registrada.' if result.created
            else 'Essa transferência já estava registrada.',
        )
        return redirect('financeiro:conta_detalhe', pk=result.transferencia.origem_id)
    return render(request, 'financeiro/movimento_form.html', context)


@gerente_required
@require_http_methods(['GET', 'POST'])
@requer_fechamento_em_dia
def estorno(request: HttpRequest, pk: int) -> HttpResponse:
    lancamento = _ledger_or_404(pk)
    context = {
        **_base_context(request),
        'titulo': 'Estornar lançamento',
        'acao': 'estorno',
        'lancamento': lancamento,
        'data_movimento': request.POST.get('data_movimento', date.today().isoformat()),
        'motivo': request.POST.get('motivo', ''),
    }
    if request.method == 'POST':
        try:
            result = estornar_lancamento(
                actor=request.user,
                lancamento=lancamento,
                movement_date=context['data_movimento'],
                reason=context['motivo'],
                idempotency_key=context['chave_idempotencia'],
            )
        except FinanceOperationError as error:
            messages.error(request, str(error))
            return render(request, 'financeiro/movimento_form.html', context, status=400)
        messages.success(
            request,
            'Estorno registrado.' if result.created else 'Esse estorno já estava registrado.',
        )
        return redirect('financeiro:conta_detalhe', pk=lancamento.conta_id)
    return render(request, 'financeiro/movimento_form.html', context)


@gerente_required
@require_http_methods(['GET', 'POST'])
@requer_fechamento_em_dia
def pix_confirmacao(request: HttpRequest) -> HttpResponse:
    context = {
        **_base_context(request),
        'titulo': 'Confirmar Pix',
        'pix_id': request.POST.get('pix_id', request.GET.get('pix_id', '')),
        'conta_id': request.POST.get('conta_id', request.GET.get('conta_id', '')),
        'data_confirmacao': request.POST.get(
            'data_confirmacao', date.today().isoformat(),
        ),
        'motivo': request.POST.get('motivo', ''),
    }
    if request.method == 'POST':
        try:
            result = confirmar_pix(
                actor=request.user,
                pagamento=context['pix_id'],
                account=context['conta_id'],
                confirmation_date=context['data_confirmacao'],
                reason=context['motivo'],
                idempotency_key=context['chave_idempotencia'],
            )
        except FinanceOperationError as error:
            messages.error(request, str(error))
            return render(request, 'financeiro/pix_form.html', context, status=400)
        messages.success(
            request,
            'Pix confirmado.' if result.created else 'Esse Pix já estava confirmado.',
        )
        return redirect('financeiro:conta_detalhe', pk=result.recebimento.conta_id)
    return render(request, 'financeiro/pix_form.html', context)


@gerente_required
@require_http_methods(['POST'])
@requer_fechamento_em_dia
def restituicao_cartao(request, pk):
    if not settings.REGISTRO_CARTAO_TON:
        raise Http404
    get_object_or_404(ConferenciaRestituicaoCartao, pk=pk)
    try:
        via = request.POST.get('via')
        if via not in {'operadora', 'conta'} or (via == 'conta' and not request.POST.get('conta_id')):
            raise FinanceOperationError('Selecione como o cliente recebeu a restituição.')
        confirmar_restituicao_cartao(request.user, pk, request.POST.get('referencia'), request.POST.get('valor'),
                                    conta_saida=request.POST.get('conta_id') if via == 'conta' else None)
    except FinanceOperationError as error:
        messages.error(request, str(error))
    except OperationalError as error:
        from .services import _is_recoverable_sqlite_lock
        if not _is_recoverable_sqlite_lock(error):
            raise
        messages.error(request, 'A conferência está ocupada. Atualize antes de reenviar.')
    else:
        messages.success(request, 'Restituição confirmada.')
    return redirect('financeiro:painel')


@gerente_required
@require_http_methods(['GET', 'POST'])
@requer_fechamento_em_dia
def cartao_liquidacao(request: HttpRequest) -> HttpResponse:
    selected = request.POST.getlist('recebiveis')
    context = {
        **_base_context(request),
        'titulo': 'Liquidar cartão',
        'conferir_cartao': settings.REGISTRO_CARTAO_TON,
        'valor_no_extrato': request.POST.get('valor_no_extrato', ''),
        'conta_id': request.POST.get('conta_id', request.GET.get('conta_id', '')),
        'data_deposito': request.POST.get('data_deposito', timezone.localdate().isoformat()),
        'referencia_operadora': request.POST.get('referencia_operadora', ''),
        'motivo': request.POST.get('motivo', ''),
    }
    if request.method == 'POST':
        try:
            result = liquidar_cartao(
                actor=request.user,
                account=context['conta_id'],
                deposit_date=context['data_deposito'],
                valor_no_extrato=context['valor_no_extrato'],
                operator_reference=context['referencia_operadora'],
                installments=[
                    {'recebivel_id': pk, 'taxas': request.POST.get(f'taxa_{pk}', '')}
                    for pk in selected
                ],
                reason=context['motivo'],
                idempotency_key=context['chave_idempotencia'],
            )
        except FinanceOperationError as error:
            messages.error(request, str(error))
            status = 400
        else:
            messages.success(
                request,
                'Liquidação registrada.' if result.created
                else 'Essa liquidação já estava registrada.',
            )
            return redirect('financeiro:conta_detalhe', pk=result.deposito.conta_id)
    else:
        status = 200
    context['parcelas_cartao'] = [
        {
            'id': item.pk,
            'venda_id': (
                item.pagamento_troca.recebimento.troca.venda_id
                if item.pagamento_troca_id else item.pagamento_origem.recebimento.venda_id
            ),
            'troca': bool(item.pagamento_troca_id),
            'modalidade': item.pagamento_efetivo.get_modalidade_cartao_display(),
            'data': item.data_aprovacao,
            'bruto': item.valor_pendente,
            'previsao': item.data_prevista_deposito,
            'cotacao': getattr(item.pagamento_efetivo, 'cotacao_cartao', None),
            'taxa': request.POST.get(f'taxa_{item.pk}', '' if settings.REGISTRO_CARTAO_TON else '0,00'),
            'selecionada': str(item.pk) in selected,
        }
        for item in recebiveis_cartao_pendentes()
    ]
    return render(request, 'financeiro/cartao_form.html', context, status=status)


def _conta_pagar_recorrente(request: HttpRequest, context: dict) -> HttpResponse:
    fields = {
        'description': context['descricao'],
        'category': context['categoria'],
        'amount': context['valor'],
        'first_due_date': context['data_vencimento'],
        'contract_end_date': context['fim_contrato'],
        'reason': context['motivo'],
        'idempotency_key': context['chave_idempotencia'],
    }
    signature_data = {'actor': request.user.pk, **fields}
    salt = 'financeiro.contas-pagar-recorrentes'
    if request.POST.get('operacao') == 'confirmar_recorrencia':
        try:
            signed = signing.loads(request.POST.get('assinatura_recorrencia', ''), salt=salt)
        except signing.BadSignature as error:
            raise FinanceOperationError('Revise os vencimentos antes de confirmar.') from error
        if signed != signature_data:
            raise FinanceOperationError('Os dados mudaram. Revise os vencimentos novamente.')
        result = criar_contas_pagar_recorrentes(actor=request.user, **fields)
        messages.success(
            request,
            f'{result.contas.count()} contas mensais registradas.'
            if result.created else 'As contas mensais já estavam registradas.',
        )
        return redirect('financeiro:painel')

    preview = preview_contas_pagar_recorrentes(
        first_due_date=fields['first_due_date'],
        contract_end_date=fields['contract_end_date'],
        amount=fields['amount'],
    )
    context.update({
        'previsao_recorrencia': preview.datas,
        'valor_mensal': preview.valor,
        'valor_contrato': preview.valor * len(preview.datas),
        'assinatura_recorrencia': signing.dumps(signature_data, salt=salt),
    })
    return render(request, 'financeiro/conta_pagar_form.html', context)


@gerente_required
@require_http_methods(['GET', 'POST'])
@requer_fechamento_em_dia
def conta_pagar_nova(request: HttpRequest) -> HttpResponse:
    context = {
        **_base_context(request),
        'titulo': 'Nova conta a pagar',
        'acao': 'conta_pagar_nova',
        'descricao': request.POST.get('descricao', ''),
        'categoria': request.POST.get('categoria', ''),
        'valor': request.POST.get('valor', ''),
        'data_vencimento': request.POST.get(
            'data_vencimento', date.today().isoformat(),
        ),
        'motivo': request.POST.get('motivo', ''),
        'frequencia': request.POST.get('frequencia', 'avulsa'),
        'fim_contrato': request.POST.get('fim_contrato', ''),
        'chave_categoria': uuid.uuid4().hex,
        'categorias_conta': CategoriaContaPagar.objects.values_list('nome', flat=True),
    }
    if request.method == 'POST':
        try:
            if context['frequencia'] == 'mensal':
                return _conta_pagar_recorrente(request, context)
            result = criar_conta_pagar(
                actor=request.user,
                description=context['descricao'],
                category=context['categoria'],
                amount=context['valor'],
                due_date=context['data_vencimento'],
                reason=context['motivo'],
                idempotency_key=context['chave_idempotencia'],
            )
        except FinanceOperationError as error:
            messages.error(request, str(error))
            return render(request, 'financeiro/conta_pagar_form.html', context, status=400)
        messages.success(
            request,
            'Conta a pagar registrada.' if result.created
            else 'A conta a pagar já estava registrada.',
        )
        return redirect('financeiro:painel')
    return render(request, 'financeiro/conta_pagar_form.html', context)


@gerente_required
@require_http_methods(['GET', 'POST'])
@requer_fechamento_em_dia
def conta_pagar_compra(request: HttpRequest) -> HttpResponse:
    context = {
        **_base_context(request),
        'titulo': 'Gerar conta de compra recebida',
        'acao': 'conta_pagar_compra',
        'pedidos': listar_pedidos_elegiveis_conta_pagar(),
        'pedido_id': request.POST.get('pedido_id', request.GET.get('pedido_id', '')),
        'valor': request.POST.get('valor', ''),
        'data_vencimento': request.POST.get(
            'data_vencimento', date.today().isoformat(),
        ),
        'motivo': request.POST.get('motivo', ''),
    }
    if request.method == 'POST':
        try:
            result = criar_conta_pagar_de_compra(
                actor=request.user,
                pedido=context['pedido_id'],
                amount=context['valor'],
                due_date=context['data_vencimento'],
                reason=context['motivo'],
                idempotency_key=context['chave_idempotencia'],
            )
        except FinanceOperationError as error:
            messages.error(request, str(error))
            return render(request, 'financeiro/conta_pagar_form.html', context, status=400)
        messages.success(
            request,
            'Conta da compra registrada.' if result.created
            else 'A conta da compra já estava registrada.',
        )
        return redirect('financeiro:painel')
    return render(request, 'financeiro/conta_pagar_form.html', context)


@gerente_required
@require_http_methods(['GET', 'POST'])
@requer_fechamento_em_dia
def conta_pagar_pagamento(request: HttpRequest, pk: int) -> HttpResponse:
    payable = _payable_or_404(pk)
    context = {
        **_base_context(request),
        'titulo': 'Pagar conta a pagar',
        'acao': 'conta_pagar_pagamento',
        'conta_pagar': payable,
        'conta_id': request.POST.get('conta_id', ''),
        'valor': request.POST.get('valor', number_format(payable.valor, 2, force_grouping=True)),
        'data_pagamento': request.POST.get(
            'data_pagamento', date.today().isoformat(),
        ),
        'motivo': request.POST.get('motivo', ''),
    }
    if request.method == 'POST':
        try:
            result = pagar_conta_pagar(
                actor=request.user,
                conta_pagar=payable,
                account=context['conta_id'],
                payment_date=context['data_pagamento'],
                amount=context['valor'],
                reason=context['motivo'],
                idempotency_key=context['chave_idempotencia'],
            )
        except FinanceOperationError as error:
            messages.error(request, str(error))
            return render(request, 'financeiro/conta_pagar_form.html', context, status=400)
        messages.success(
            request,
            'Pagamento registrado.' if result.created
            else 'Esse pagamento já estava registrado.',
        )
        return redirect('financeiro:painel')
    return render(request, 'financeiro/conta_pagar_form.html', context)


@gerente_required
@require_http_methods(['GET', 'POST'])
@requer_fechamento_em_dia
def conta_pagar_estorno(request: HttpRequest, pk: int) -> HttpResponse:
    payment = _payable_payment_or_404(pk)
    context = {
        **_base_context(request),
        'titulo': 'Estornar pagamento de conta',
        'acao': 'conta_pagar_estorno',
        'pagamento': payment,
        'data_movimento': request.POST.get(
            'data_movimento', date.today().isoformat(),
        ),
        'motivo': request.POST.get('motivo', ''),
    }
    if request.method == 'POST':
        try:
            result = estornar_pagamento_conta_pagar(
                actor=request.user,
                pagamento=payment,
                movement_date=context['data_movimento'],
                reason=context['motivo'],
                idempotency_key=context['chave_idempotencia'],
            )
        except FinanceOperationError as error:
            messages.error(request, str(error))
            return render(request, 'financeiro/conta_pagar_form.html', context, status=400)
        messages.success(
            request,
            'Estorno do pagamento registrado.' if result.created
            else 'Esse estorno já estava registrado.',
        )
        return redirect('financeiro:painel')
    return render(request, 'financeiro/conta_pagar_form.html', context)
