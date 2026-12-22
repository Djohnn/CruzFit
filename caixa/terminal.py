from django.db import IntegrityError, transaction
from django.db.models import F

from caixa.models import CobrancaTerminal, EventoTerminal, PedidoTerminal
from caixa.services import CaixaOperationError, finalizar_venda
from vendas.services import previsualizar_venda


@transaction.atomic
def preparar_terminal(actor, session, key, dados, revisao):
    if not session.aberta or not session.__class__.objects.filter(pk=session.pk, aberta=True).exists():
        raise CaixaOperationError('Abra o caixa antes de preparar a maquininha.')
    if not key or len(key) > 64:
        raise CaixaOperationError('Chave da venda inválida.')
    try:
        with transaction.atomic():
            pedido, novo = PedidoTerminal.objects.get_or_create(
                chave=key, defaults=dict(operador=actor, sessao=session, dados=dados, revisao=revisao),
            )
    except IntegrityError as error:
        raise CaixaOperationError('Recupere a cobrança pendente deste operador.') from error
    if pedido.abandonado or pedido.operador_id != actor.pk or pedido.dados != dados or pedido.revisao != revisao:
        raise CaixaOperationError('Esta cobrança já tem outra revisão. Abra a pendência original.')
    if novo:
        for indice, linha in enumerate(revisao['payments'], 1):
            if linha[-1]:
                CobrancaTerminal.objects.create(pedido=pedido, posicao=indice, cotacao=linha[-1])
    return pedido


@transaction.atomic
def atualizar_cobranca(actor, pedido, linha, acao, evidencia, versao):
    pedido = PedidoTerminal.objects.select_for_update().get(pk=pedido.pk, operador=actor)
    if pedido.abandonado:
        raise CaixaOperationError('Este pedido foi encerrado.')
    if not str(linha).isdecimal() or not str(versao).isdecimal():
        raise CaixaOperationError('Atualize a cobrança antes de continuar.')
    cobranca = pedido.cobrancas.filter(pk=linha).first()
    if not cobranca or pedido.operador_id != actor.pk or pedido.venda_id:
        raise CaixaOperationError('Cobrança indisponível.')
    transicoes = {'iniciar': ('pendente', 'incerta'), 'aprovar': ('incerta', 'aprovada'),
                  'recusar': ('incerta', 'recusada'), 'nova_tentativa': ('recusada', 'pendente')}
    if acao not in transicoes:
        raise CaixaOperationError('Escolha uma operação válida.')
    anterior, novo = transicoes[acao]
    evidencia = evidencia.strip()
    if acao in {'aprovar', 'recusar'} and not 1 <= len(evidencia) <= 100:
        raise CaixaOperationError('Informe a referência ou o comprovante conferido no terminal.')
    campos = {'estado': novo}
    if acao == 'aprovar':
        campos['referencia'] = evidencia.upper()
    try:
        alterou = pedido.cobrancas.filter(pk=linha, estado=anterior, versao=versao).update(versao=F('versao') + 1, **campos)
    except IntegrityError as error:
        raise CaixaOperationError('Esta referência já confirmou outra cobrança.') from error
    if not alterou:
        raise CaixaOperationError('A operação já mudou. Confira o estado antes de continuar.')
    EventoTerminal.objects.create(cobranca=cobranca, operador=actor, estado=novo,
                                  evidencia=evidencia if acao in {'aprovar', 'recusar'} else acao)


@transaction.atomic
def desistir_terminal(actor, pedido):
    pedido = PedidoTerminal.objects.select_for_update().get(pk=pedido.pk, operador=actor)
    if pedido.venda_id or pedido.cobrancas.exclude(estado__in=['pendente', 'recusada']).exists():
        raise CaixaOperationError('Há uma autorização pendente de conferência ou já aprovada.')
    pedido.abandonado = True
    pedido.save(update_fields=['abandonado'])


@transaction.atomic
def concluir_terminal(actor, pedido):
    pedido = PedidoTerminal.objects.select_for_update().get(pk=pedido.pk, operador=actor)
    if pedido.venda_id:
        return pedido.venda_id
    if pedido.abandonado or not pedido.cobrancas.exists() or pedido.cobrancas.exclude(estado='aprovada').exists():
        raise CaixaOperationError('Confira todas as cobranças na maquininha antes de concluir.')
    dados = pedido.dados
    itens = {k: dados[k] for k in ('product_ids', 'quantities', 'discount', 'item_discounts')}
    previa = previsualizar_venda(actor=actor, **itens)
    linhas = [[i.product_id, str(i.quantity), str(i.unit_price), str(i.net)] for i in previa.lines]
    if linhas != pedido.revisao['lines'] or str(previa.total) != pedido.revisao['total']:
        raise CaixaOperationError('A venda mudou. Preserve as autorizações para conferência.')
    resultado = finalizar_venda(actor=actor, sessao=pedido.sessao, idempotency_key=pedido.chave,
                               motivo='Venda registrada no Caixa', pagamentos=dados['pagamentos'], **itens)
    pedido.venda = resultado.sale
    pedido.save(update_fields=['venda'])
    return pedido.venda_id
