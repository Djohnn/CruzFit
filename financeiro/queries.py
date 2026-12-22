from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Sum
from django.utils import timezone

from caixa.models import PagamentoTroca, PagamentoVenda

from .models import ContaFinanceira, LancamentoFinanceiro, RecebivelCartao
from .services import calcular_saldo


def listar_contas() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for conta in ContaFinanceira.objects.filter(ativo=True).order_by('nome', 'pk'):
        rows.append({
            'conta': conta,
            'saldo': calcular_saldo(conta),
            'receita_operacional': conta.receita_operacional(),
        })
    return rows


def pix_pendentes():
    return PagamentoVenda.objects.filter(
        forma='PIX',
        recebimento_pix_financeiro__isnull=True,
    ).select_related('recebimento__venda').order_by('recebimento__criada_em', 'pk')


def pix_trocas_pendentes():
    return PagamentoTroca.objects.filter(
        forma='PIX', recebimento_pix_financeiro__isnull=True,
    ).select_related('recebimento__troca__venda').order_by('recebimento__criada_em', 'pk')


def recebiveis_cartao_pendentes():
    return RecebivelCartao.objects.filter(
        cancelado=False,
        liquidacao__isnull=True,
    ).select_related(
        'pagamento_origem__recebimento__venda',
        'pagamento_troca__recebimento__troca__venda',
    ).order_by('data_aprovacao', 'pk')


def cobrancas_parceladas_a_conferir(hoje=None):
    if not settings.REGISTRO_CARTAO_TON:
        return []
    hoje = hoje or timezone.localdate()
    return recebiveis_cartao_pendentes().filter(
        data_aprovacao__lte=hoje - timedelta(days=30),
        pagamento_origem__cotacao_cartao__quantidade__in=(2, 3, 4),
    )


def receita_operacional_consolidada() -> Decimal:
    total = sum(
        (
            conta.receita_operacional()
            for conta in ContaFinanceira.objects.filter(ativo=True)
        ),
        Decimal('0.00'),
    )
    return total.quantize(Decimal('0.01'))


def historico_conta(conta: ContaFinanceira):
    return conta.lancamentos.select_related('responsavel').order_by(
        '-data_movimento', '-criado_em', '-pk',
    )


def saldo_consolidado() -> Decimal:
    total_initial = ContaFinanceira.objects.filter(ativo=True).aggregate(
        total=Sum('saldo_inicial'),
    )['total'] or Decimal('0.00')
    credits = LancamentoFinanceiro.objects.filter(
        conta__ativo=True,
        direcao=LancamentoFinanceiro.Direcao.CREDITO,
    ).aggregate(total=Sum('valor'))['total'] or Decimal('0.00')
    debits = LancamentoFinanceiro.objects.filter(
        conta__ativo=True,
        direcao=LancamentoFinanceiro.Direcao.DEBITO,
    ).aggregate(total=Sum('valor'))['total'] or Decimal('0.00')
    return (total_initial + credits - debits).quantize(Decimal('0.01'))
