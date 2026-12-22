from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import OperationalError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from caixa.models import PedidoTerminal
from caixa.services import CaixaOperationError
from caixa.terminal import atualizar_cobranca, concluir_terminal, desistir_terminal
from estoque.services import StockOperationError
from vendas.services import SaleOperationError


@login_required(login_url='login')
@require_http_methods(['GET', 'POST'])
def terminal(request, pk):
    if not settings.CONFIRMACAO_TERMINAL:
        raise Http404
    pedido = get_object_or_404(PedidoTerminal, pk=pk, operador=request.user)
    if pedido.abandonado:
        return redirect('vendas:registrar_venda')
    if pedido.venda_id:
        return redirect('vendas:venda_detalhe', pk=pedido.venda_id)
    if request.method == 'POST':
        try:
            acao = request.POST.get('acao')
            if acao == 'desistir':
                desistir_terminal(request.user, pedido)
                return redirect('vendas:registrar_venda')
            if acao == 'concluir':
                sale_id = concluir_terminal(request.user, pedido)
                return redirect('vendas:venda_detalhe', pk=sale_id)
            atualizar_cobranca(request.user, pedido, request.POST.get('linha'), acao,
                               request.POST.get('evidencia', ''), request.POST.get('versao'))
            if acao == 'iniciar':
                messages.success(request, 'Tentativa iniciada. Use a maquininha uma única vez e confira o comprovante.')
        except (CaixaOperationError, SaleOperationError, StockOperationError) as error:
            messages.error(request, str(error))
        except OperationalError as error:
            from caixa.services import _is_recoverable_sqlite_lock
            if not _is_recoverable_sqlite_lock(error):
                raise
            messages.error(request, 'Atualize a página e confira o estado da cobrança.')
        return redirect('vendas:terminal', pk=pk)
    return render(request, 'terminal_venda.html', {
        'pedido': pedido, 'pronto': not pedido.cobrancas.exclude(estado='aprovada').exists(),
    })
