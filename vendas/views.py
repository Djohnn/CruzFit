import json
import uuid
from dataclasses import asdict
from decimal import Decimal
from itertools import zip_longest

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.http import (
    HttpResponseNotFound,
    JsonResponse,
    QueryDict,
)
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods

from caixa.cotacao_cartao import CotacaoCartaoInvalida, cotar_cartao
from caixa.models import (
    PagamentoVenda,
    PedidoTerminal,
    PendenciaCancelamentoVenda,
    PendenciaDevolucaoVenda,
    RecebimentoVenda,
    RestituicaoVenda,
    SessaoCaixa,
)
from caixa.services import CARD_FIELDS, CaixaOperationError, previsualizar_recebimento
from caixa.services import finalizar_venda as finalizar_venda_service
from estoque.models import (
    Produto,
)
from estoque.services import (
    ReversalOperationError,
    StockOperationError,
)
from estoque.views import _selected_reversal_lines, gerente_required

from .models import Venda, VendaTroca
from .services import SaleOperationError, previsualizar_venda
from .services import cancelar_venda as cancelar_venda_service
from .services import devolver_venda as devolver_venda_service


@login_required(login_url='login')
@require_http_methods(['POST'])
def simular_cartao(request):
    if not (settings.SIMULADOR_CARTAO_TON or settings.REGISTRO_CARTAO_TON):
        return HttpResponseNotFound()
    if not (
        request.user.is_active
        and (request.user.is_superuser or getattr(request.user, 'cargo', '') in {'G', 'V', 'C'})
    ):
        return JsonResponse({'erro': 'Usuário sem acesso ao Caixa.'}, status=403)
    try:
        cotacao = cotar_cartao(
            valor=request.POST.get('valor'),
            bandeira=request.POST.get('bandeira', ''),
            modalidade=request.POST.get('modalidade', ''),
            parcelas=int(request.POST.get('parcelas', '')),
            politica=request.POST.get('politica', ''),
        )
    except CotacaoCartaoInvalida as error:
        return JsonResponse({'erro': str(error)}, status=400)
    except ValueError:
        return JsonResponse({'erro': 'Informe uma quantidade de parcelas válida.'}, status=400)
    return JsonResponse(asdict(cotacao))


@login_required(login_url='login')
@require_http_methods(['GET', 'POST'])
def registrar_venda(request):
    item_discounts = {
        pk: (
            request.POST.get(f'desconto_modo_{pk}', 'reais'),
            request.POST.get(f'desconto_item_{pk}', '0'),
        )
        for pk in request.POST.getlist('produto')
    }
    session = SessaoCaixa.objects.filter(aberta=True).first()
    preview = None
    payment_preview = None
    payments = []
    previewed = False
    review_signature = ''
    if request.method == 'POST':
        try:
            action = request.POST.get('acao', '')
            raw_payments = request.POST.get('pagamentos_json')
            if raw_payments:
                try:
                    payments = json.loads(raw_payments)
                except json.JSONDecodeError as error:
                    raise CaixaOperationError('Revise as parcelas de pagamento informadas.') from error
                if not isinstance(payments, list):
                    raise CaixaOperationError('Informe as parcelas de pagamento da venda.')
            else:
                payments = _posted_payment_lines(request.POST) or None
            if payments is not None:
                payments = [
                    {
                        'forma': str(line.get('forma', '')),
                        **({'canal_pix': line['canal_pix']} if 'canal_pix' in line else {}),
                        'valor_aplicado': str(line.get('valor_aplicado', '')),
                        'valor_entregue': str(line.get('valor_entregue', '')),
                        **{field: str(line.get(field) or '') for field in CARD_FIELDS},
                    }
                    for line in payments
                    if isinstance(line, dict) and any(
                        str(line.get(field, '')).strip()
                        for field in ('forma', 'valor_aplicado', 'valor_entregue')
                    )
                ]
            if (
                any(line['forma'].strip().upper() == 'CARTAO' for line in payments or [])
                or (
                    action not in {'revisar', 'confirmar'}
                    and request.POST.get('forma_pagamento', '').strip().upper() == 'CARTAO'
                )
            ):
                raise CaixaOperationError('Selecione cartão de crédito ou débito.')
            key = request.POST.get('chave_idempotencia')
            completed = (
                RecebimentoVenda.objects.select_related('sessao').filter(
                    chave_idempotencia=key, responsavel=request.user,
                ).first() if action == 'confirmar' and key else None
            )
            if completed:
                try:
                    reviewed = signing.loads(request.POST.get('assinatura_revisao', ''), salt='caixa.checkout-review')
                except signing.BadSignature as error:
                    raise CaixaOperationError('A revisão não é válida.') from error
                if (
                    request.POST.get('revisao_confirmada') != '1'
                    or reviewed.get('key') != key
                    or reviewed.get('actor') != request.user.pk
                    or reviewed.get('session') != completed.sessao_id
                    or request.POST.get('total_confirmado', '').replace(',', '.') != str(completed.valor_total)
                ):
                    raise CaixaOperationError('Os dados da venda mudaram após a revisão.')
                session = completed.sessao
            elif action in {'revisar', 'confirmar'}:
                if not session:
                    raise CaixaOperationError('Abra uma sessão de caixa antes de registrar a venda.')
                preview = previsualizar_venda(
                    actor=request.user,
                    product_ids=request.POST.getlist('produto'),
                    quantities=request.POST.getlist('quantidade'),
                    discount=request.POST.get('desconto') or '0',
                    item_discounts=item_discounts,
                )
                payments = payments if payments is not None else []
                payment_preview = previsualizar_recebimento(
                    payments=payments, total=preview.total,
                )
                previewed = True
                review_payload = {
                    'key': key,
                    'actor': request.user.pk,
                    'session': session.pk,
                    'session_version': session.versao,
                    'lines': [
                        [line.product_id, str(line.quantity), str(line.unit_price), str(line.net)]
                        for line in preview.lines
                    ],
                    'discount': str(preview.discount),
                    'total': str(preview.total),
                    'payments': [
                        [
                            line['forma'], str(line['valor_aplicado']),
                            str(line['valor_entregue']), str(line['troco']),
                            *([line['canal_pix']] if line['canal_pix'] else []),
                            line['cotacao_cartao'],
                        ]
                        for line in payment_preview.pagamentos
                    ],
                }
                if action == 'revisar':
                    review_signature = signing.dumps(
                        review_payload, salt='caixa.checkout-review',
                    )
                elif request.POST.get('revisao_confirmada') != '1':
                    raise CaixaOperationError('Revise os valores antes de confirmar a venda.')
                elif (
                    request.POST.get('total_confirmado', '').strip().replace(',', '.')
                    != format(preview.total, '.2f')
                ):
                    raise CaixaOperationError('O total da venda mudou. Revise os valores novamente.')
                else:
                    try:
                        signed_payload = signing.loads(
                            request.POST.get('assinatura_revisao', ''),
                            salt='caixa.checkout-review',
                        )
                    except signing.BadSignature as error:
                        raise CaixaOperationError(
                            'A revisão não é válida. Confira os valores novamente.',
                        ) from error
                    if signed_payload != review_payload:
                        raise CaixaOperationError(
                            'Os dados da venda mudaram após a revisão. Revise novamente.',
                        )
            raw_version = request.POST.get('sessao_versao')
            try:
                expected_version = int(raw_version) if raw_version else None
                if expected_version is not None and expected_version < 0:
                    raise ValueError
            except ValueError as error:
                raise CaixaOperationError('Atualize a sessão de caixa antes de confirmar.') from error

            if action not in {'revisar', 'confirmar'}:
                if any(line.get(field) for line in payments or [] for field in CARD_FIELDS):
                    raise CaixaOperationError('Revise a condição de cartão antes de confirmar a venda.')
                if not request.POST.get('forma_pagamento'):
                    raise CaixaOperationError(
                        'Revise a venda e o recebimento antes de confirmar.',
                    )
                result = finalizar_venda_service(
                    actor=request.user,
                    product_ids=request.POST.getlist('produto'),
                    quantities=request.POST.getlist('quantidade'),
                    discount=request.POST.get('desconto') or '0',
                    item_discounts=item_discounts,
                    payment_method=request.POST.get('forma_pagamento') or '',
                    pagamentos=payments,
                    sessao=request.POST.get('sessao_id') or None,
                    versao_esperada=expected_version,
                    motivo='Venda registrada no Caixa',
                    idempotency_key=request.POST.get('chave_idempotencia'),
                )
            elif action == 'confirmar':
                if settings.CONFIRMACAO_TERMINAL and not completed and any(
                    line['forma'] in PagamentoVenda.OPCOES_CARTAO for line in payments or []
                ):
                    from caixa.terminal import preparar_terminal
                    dados = {
                        'product_ids': request.POST.getlist('produto'),
                        'quantities': request.POST.getlist('quantidade'),
                        'discount': request.POST.get('desconto') or '0',
                        'item_discounts': {k: list(v) for k, v in item_discounts.items()},
                        'pagamentos': payments,
                    }
                    pedido = preparar_terminal(request.user, session, key, dados, review_payload)
                    return redirect('vendas:terminal', pk=pedido.pk)
                result = finalizar_venda_service(
                    actor=request.user,
                    product_ids=request.POST.getlist('produto'),
                    quantities=request.POST.getlist('quantidade'),
                    discount=request.POST.get('desconto') or '0',
                    item_discounts=item_discounts,
                    pagamentos=payments,
                    sessao=session.pk,
                    versao_esperada=expected_version,
                    motivo='Venda registrada no Caixa',
                    idempotency_key=request.POST.get('chave_idempotencia'),
                )
            else:
                result = None
        except (CaixaOperationError, SaleOperationError, StockOperationError) as error:
            messages.error(request, str(error))
        else:
            if result is not None:
                messages.success(
                    request,
                    'Venda registrada com sucesso.'
                    if result.created
                    else 'Essa venda já foi registrada.',
                )
                return redirect('vendas:venda_detalhe', pk=result.sale.pk)

    posted = request.POST if request.method == 'POST' else request.GET
    linhas = [
        {
            'produto': produto, 'quantidade': quantidade,
            'desconto_modo': item_discounts.get(produto, ('reais', '0'))[0],
            'desconto_item': item_discounts.get(produto, ('reais', '0'))[1],
        }
        for produto, quantidade in zip_longest(
            request.POST.getlist('produto'),
            request.POST.getlist('quantidade'),
            fillvalue='',
        )
    ] if request.method == 'POST' else [{'produto': '', 'quantidade': '1'}]
    produtos = list(Produto.objects.filter(ativo=True).order_by('nome', 'cor', 'tamanho', 'pk'))
    catalogo = [
        {
            'id': produto.pk,
            'nome': produto.nome,
            'modelo': produto.modelo,
            'cor': produto.cor,
            'tamanho': produto.get_tamanho_display() if produto.tamanho else '',
            'label': produto.variacao_label,
            'codigo_barras': produto.codigo_barras or '',
            'preco': str(produto.preco_venda),
            'estoque': str(produto.quantidade),
        }
        for produto in produtos
    ]
    if request.method == 'POST':
        payments = _posted_payment_lines(request.POST)
        if not payments and request.POST.get('pagamentos_json'):
            try:
                payments = json.loads(request.POST['pagamentos_json'])
            except (json.JSONDecodeError, TypeError):
                payments = []
    else:
        payments = [{'forma': '', 'valor_aplicado': '', 'valor_entregue': ''}]

    return render(
        request,
        'registrar_venda.html',
        {
            'produtos': produtos,
            'catalogo': catalogo,
            'linhas': linhas or [{'produto': '', 'quantidade': '1'}],
            'desconto': posted.get('desconto', '0'),
            'forma_pagamento': posted.get('forma_pagamento', ''),
            'taxa_pix_maquininha_pb': PagamentoVenda.TAXA_PIX_MAQUININHA_PB,
            'formas_pagamento': PagamentoVenda.FORMAS_CHECKOUT,
            'pedido_terminal': PedidoTerminal.objects.filter(
                operador=request.user, venda__isnull=True, abandonado=False,
            ).first() if settings.CONFIRMACAO_TERMINAL else None,
            'terminal_na_revisao': settings.CONFIRMACAO_TERMINAL and payment_preview and any(
                linha.get('cotacao_cartao') for linha in payment_preview.pagamentos
            ),
            'registro_cartao_ton': settings.REGISTRO_CARTAO_TON,
            'simulador_cartao_ton': settings.SIMULADOR_CARTAO_TON,
            'chave_idempotencia': posted.get('chave_idempotencia') or uuid.uuid4().hex,
            'sessao_caixa': session,
            'preview': preview,
            'payment_preview': payment_preview,
            'pagamentos': payments or [{'forma': '', 'valor_aplicado': '', 'valor_entregue': ''}],
            'previewed': previewed and request.POST.get('acao') == 'revisar',
            'assinatura_revisao': review_signature,
        },
    )


def _posted_payment_lines(post: QueryDict) -> list[dict[str, str]]:
    names = ('forma_parcela', 'valor_aplicado', 'valor_entregue', *CARD_FIELDS, *(('canal_pix',) if 'canal_pix' in post else ()))
    fields = ('forma', *names[1:])
    return [
        dict(zip(fields, values, strict=True))
        for values in zip_longest(*(post.getlist(name) for name in names), fillvalue='')
        if any(value.strip() for value in values)
    ]


@login_required(login_url='login')
@require_GET
def vendas(request):
    vendas_qs = Venda.objects.select_related('responsavel', 'baixa').prefetch_related(
        'itens__produto',
    )
    historico = request.GET.get('periodo') == 'historico'
    hoje = timezone.localdate()
    if historico:
        vendas_qs = vendas_qs[:100]
    else:
        vendas_qs = vendas_qs.filter(
            criada_em__date=hoje,
            recebimento_caixa__isnull=False,
        )
    return render(request, 'vendas.html', {
        'vendas': vendas_qs, 'historico': historico, 'hoje': hoje,
    })


def _resumo_reversoes(venda, recebimento):
    if not recebimento or not any(p.cotacao_cartao for p in recebimento.pagamentos.all()):
        return None
    rows = []

    def adicionar(origem, base, restituicao):
        devido = Decimal('0')
        pago = Decimal('0')
        estados = []
        if restituicao:
            for linha in restituicao.pagamentos.select_related('conferenciarestituicaocartao'):
                conferencia = getattr(linha, 'conferenciarestituicaocartao', None)
                if conferencia is None:
                    devido += linha.valor
                    pago += linha.valor
                    continue
                devido += conferencia.total
                if conferencia.estorno_id or conferencia.saida_alternativa_id:
                    pago += conferencia.total
                    estado = 'Estorno confirmado pela operadora' if conferencia.estorno_id else 'Pago por outra via'
                else:
                    estado = 'Aguardando confirmação no Financeiro'
                estados.append(f'Cobrança #{conferencia.recebivel_id} · {estado}')
        rows.append({'origem': origem, 'base': base, 'apurado': bool(restituicao),
                     'devido': devido, 'pago': pago, 'pendente': devido - pago, 'estados': estados})

    for troca in VendaTroca.objects.filter(venda=venda, diferenca__lt=0).select_related('restituicao_troca'):
        adicionar(f'Troca #{troca.pk}', abs(troca.diferenca), getattr(troca, 'restituicao_troca', None))
    for modelo, campo, nome in (
        (PendenciaCancelamentoVenda, 'cancelamento_id', 'Cancelamento'),
        (PendenciaDevolucaoVenda, 'devolucao_id', 'Devolução'),
    ):
        for pendencia in modelo.objects.filter(recebimento=recebimento).select_related('restituicao'):
            adicionar(f'{nome} #{getattr(pendencia, campo)}', pendencia.valor_total, getattr(pendencia, 'restituicao', None))
    return rows


@login_required(login_url='login')
@require_GET
def venda_detalhe(request, pk):
    try:
        venda = Venda.objects.select_related(
            'responsavel', 'baixa'
        ).prefetch_related('itens__produto').get(pk=pk)
    except Venda.DoesNotExist:
        return HttpResponseNotFound('Venda não encontrada.')
    recebimento = RecebimentoVenda.objects.filter(venda=venda).prefetch_related(
        'pagamentos',
    ).first()
    cancelamento_pendente = PendenciaCancelamentoVenda.objects.filter(
        cancelamento__venda=venda,
    ).select_related('sessao_origem').first()
    cancelamento_restituicao = (
        RestituicaoVenda.objects.filter(
            pendencia_cancelamento=cancelamento_pendente,
        ).select_related('sessao', 'responsavel').first()
        if cancelamento_pendente else None
    )
    devolucoes_pendentes = []
    for pending in PendenciaDevolucaoVenda.objects.filter(
        devolucao__venda=venda,
    ).select_related('sessao_origem'):
        devolucoes_pendentes.append({
            'pendencia': pending,
            'restituicao': RestituicaoVenda.objects.filter(
                pendencia_devolucao=pending,
            ).select_related('sessao', 'responsavel').first(),
            'url_name': 'caixa:restituir_devolucao',
        })
    trocas = VendaTroca.objects.filter(venda=venda).prefetch_related(
        'itens_origem__produto', 'itens_destino__produto',
    )
    return render(
        request, 'venda_detalhe.html', {
            'venda': venda,
            'recebimento': recebimento,
            'is_manager': bool(
                request.user.is_active and (
                    request.user.is_superuser or getattr(request.user, 'cargo', '') == 'G'
                )
            ),
            'cancelamento_pendente': cancelamento_pendente,
            'cancelamento_restituicao': cancelamento_restituicao,
            'devolucoes_pendentes': devolucoes_pendentes,
            'trocas': trocas,
            'resumo_reversoes': _resumo_reversoes(venda, recebimento),
        },
    )


@login_required(login_url='login')
@require_GET
def venda_comprovante(request, pk):
    try:
        venda = Venda.objects.select_related(
            'responsavel', 'baixa'
        ).prefetch_related('itens__produto').get(pk=pk)
    except Venda.DoesNotExist:
        return HttpResponseNotFound('Venda não encontrada.')
    recebimento = RecebimentoVenda.objects.filter(venda=venda).prefetch_related(
        'pagamentos',
    ).first()
    trocas = VendaTroca.objects.filter(venda=venda).prefetch_related(
        'itens_origem__produto__ficha', 'itens_destino__produto__ficha',
        'recebimento_troca__pagamentos',
        'restituicao_troca__pagamentos__pagamento_original',
    )
    trocas_comprovante = [
        {
            'troca': troca,
            'valor_diferenca': abs(troca.diferenca),
            'recebimento': getattr(troca, 'recebimento_troca', None),
            'restituicao': getattr(troca, 'restituicao_troca', None),
        }
        for troca in trocas
    ]
    return render(
        request,
        'venda_comprovante.html',
        {
            'venda': venda,
            'recebimento': recebimento,
            'trocas': trocas,
            'trocas_comprovante': trocas_comprovante,
            'resumo_reversoes': _resumo_reversoes(venda, recebimento),
        },
    )


@gerente_required
@require_http_methods(['GET', 'POST'])
def cancelar_venda(request, pk):
    try:
        sale = Venda.objects.select_related('baixa').get(pk=pk)
    except Venda.DoesNotExist:
        return HttpResponseNotFound('Venda não encontrada.')

    if request.method == 'POST':
        try:
            result = cancelar_venda_service(
                actor=request.user,
                sale_id=sale.pk,
                reason=request.POST.get('motivo') or '',
                idempotency_key=request.POST.get('chave_idempotencia'),
            )
        except ReversalOperationError as error:
            messages.error(request, str(error))
        else:
            messages.success(
                request,
                'Venda cancelada.' if result.created else 'Esse cancelamento já foi registrado.',
            )
            return redirect('vendas:venda_detalhe', pk=sale.pk)
    return render(
        request,
        'cancelar_venda.html',
        {'venda': sale, 'chave_idempotencia': uuid.uuid4().hex},
    )


@gerente_required
@require_http_methods(['GET', 'POST'])
def devolver_venda(request, pk):
    try:
        sale = Venda.objects.prefetch_related('itens__produto').get(pk=pk)
    except Venda.DoesNotExist:
        return HttpResponseNotFound('Venda não encontrada.')

    if request.method == 'POST':
        item_ids, quantities = _selected_reversal_lines(request, 'item_venda')
        try:
            result = devolver_venda_service(
                actor=request.user,
                sale_id=sale.pk,
                item_ids=item_ids,
                quantities=quantities,
                reason=request.POST.get('motivo') or '',
                idempotency_key=request.POST.get('chave_idempotencia'),
            )
        except ReversalOperationError as error:
            messages.error(request, str(error))
        else:
            messages.success(
                request,
                'Devolução registrada.' if result.created else 'Essa devolução já foi registrada.',
            )
            return redirect('vendas:venda_detalhe', pk=sale.pk)
    return render(
        request,
        'devolver_venda.html',
        {'venda': sale, 'chave_idempotencia': uuid.uuid4().hex},
    )
