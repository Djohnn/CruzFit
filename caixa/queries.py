"""Read-only Caixa queries and filtered, paginated session history."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from urllib.parse import urlencode

from django.core.paginator import Page, Paginator
from django.db.models import (
    BigIntegerField,
    Case,
    CharField,
    DecimalField,
    ExpressionWrapper,
    F,
    Q,
    QuerySet,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Cast, Concat

from .models import (
    FechamentoCaixa,
    PagamentoRestituicao,
    PagamentoRestituicaoTroca,
    PagamentoTroca,
    PagamentoVenda,
    RecebimentoTroca,
    RecebimentoVenda,
    RestituicaoTroca,
    SangriaCaixa,
    SessaoCaixa,
    SuprimentoCaixa,
)

HISTORY_PER_PAGE = 20
HISTORY_TYPES = {"", "RECEBIMENTO", "TROCA", "RESTITUICAO", "SUPRIMENTO", "SANGRIA"}


@dataclass(frozen=True)
class TotalPagamentoFechamento:
    forma: str
    vendas: Decimal
    devolucoes: Decimal
    liquido: Decimal
    detalhes: tuple["TotalPagamentoFechamento", ...] = ()


@dataclass(frozen=True)
class ExtratoFechamento:
    pagamentos: tuple[TotalPagamentoFechamento, ...]
    vendas_dinheiro: Decimal
    devolucoes_dinheiro: Decimal
    reforcos: Decimal
    sangrias: Decimal
    movimentos: tuple[tuple[str, SangriaCaixa | SuprimentoCaixa], ...]


def restituicoes_confirmadas(sessao, fechamento=None):
    from financeiro.models import ConferenciaRestituicaoCartao

    origens = Q(pagamento_venda__restituicao__sessao=sessao) | Q(pagamento_troca__restituicao__sessao=sessao)
    operadora = Q(estorno__isnull=False)
    alternativa = Q(saida_alternativa__isnull=False)
    if fechamento:
        operadora &= Q(estorno__criada_em__lte=fechamento.fechada_em)
        alternativa &= Q(saida_alternativa__criado_em__lte=fechamento.fechada_em)
    valores = ConferenciaRestituicaoCartao.objects.filter(origens).aggregate(
        operadora=Sum('estorno__valor', filter=operadora, default=Decimal('0.00')),
        alternativa=Sum('saida_alternativa__valor', filter=alternativa, default=Decimal('0.00')),
    )
    valores['total'] = valores['operadora'] + valores['alternativa']
    return valores


def resumo_cobrancas_cartao(sessao, fechamento=None):
    pagamentos = PagamentoVenda.objects.filter(recebimento__sessao=sessao, cotacao_cartao__isnull=False)
    if fechamento:
        pagamentos = pagamentos.filter(recebimento__criada_em__lte=fechamento.fechada_em)
    totais = {campo: Decimal('0.00') for campo in ('base', 'acrescimo', 'bruto', 'taxa_estimada', 'liquido_estimado')}
    quantidade = 0
    for cotacao in pagamentos.values_list('cotacao_cartao', flat=True):
        quantidade += 1
        for campo in totais:
            totais[campo] += Decimal(cotacao[campo])
    return dict(quantidade=quantidade, **totais)


def extrato_fechamento(
    sessao: SessaoCaixa, fechamento: FechamentoCaixa | None = None,
) -> ExtratoFechamento:
    vendas = PagamentoVenda.objects.filter(recebimento__sessao=sessao)
    devolucoes = PagamentoRestituicao.objects.filter(restituicao__sessao=sessao)
    reforcos = SuprimentoCaixa.objects.filter(sessao=sessao)
    sangrias = SangriaCaixa.objects.filter(sessao=sessao)
    if fechamento:
        corte = fechamento.fechada_em
        vendas = vendas.filter(recebimento__criada_em__lte=corte)
        devolucoes = devolucoes.filter(restituicao__criada_em__lte=corte)
        reforcos = reforcos.filter(criada_em__lte=corte)
        sangrias = sangrias.filter(criada_em__lte=corte)

    vendidos = {
        (forma, modalidade): total
        for forma, modalidade, total in vendas.order_by().values('forma', 'modalidade_cartao')
        .annotate(total=Sum('valor_aplicado')).values_list('forma', 'modalidade_cartao', 'total')
    }
    devolvidos = {
        (forma, modalidade): total
        for forma, modalidade, total in devolucoes.order_by()
        .values('pagamento_original__forma', 'pagamento_original__modalidade_cartao')
        .annotate(total=Sum('valor'))
        .values_list('pagamento_original__forma', 'pagamento_original__modalidade_cartao', 'total')
    }
    trocas = PagamentoTroca.objects.filter(recebimento__sessao=sessao)
    restituidas_troca = PagamentoRestituicaoTroca.objects.filter(restituicao__sessao=sessao)
    if fechamento:
        trocas = trocas.filter(recebimento__criada_em__lte=fechamento.fechada_em)
        restituidas_troca = restituidas_troca.filter(restituicao__criada_em__lte=fechamento.fechada_em)
    for payment in trocas:
        key = (payment.forma, payment.modalidade_cartao)
        vendidos[key] = vendidos.get(key, Decimal('0.00')) + payment.valor_aplicado
    for refund in restituidas_troca.select_related('pagamento_original'):
        key = (refund.pagamento_original.forma, refund.pagamento_original.modalidade_cartao)
        devolvidos[key] = devolvidos.get(key, Decimal('0.00')) + refund.valor
    totais_gravados = fechamento.totais_por_forma if fechamento else {}
    zero = Decimal('0.00')
    pagamentos = []
    for codigo, forma in PagamentoVenda.FORMA_PAGAMENTO_CHOICES:
        vendido = vendidos.get((codigo, ''), zero)
        devolvido = devolvidos.get((codigo, ''), zero)
        detalhes = []
        if codigo == 'CARTAO':
            if vendido or devolvido:
                detalhes.append(TotalPagamentoFechamento(
                    'Sem modalidade informada', vendido, devolvido, vendido - devolvido,
                ))
            for modalidade, label in PagamentoVenda.MODALIDADES_CARTAO:
                subtotal = vendidos.get((codigo, modalidade), zero)
                restituidas = devolvidos.get((codigo, modalidade), zero)
                detalhes.append(TotalPagamentoFechamento(
                    label, subtotal, restituidas, subtotal - restituidas,
                ))
                vendido += subtotal
                devolvido += restituidas
        liquido = Decimal(totais_gravados.get(codigo, vendido - devolvido))
        pagamentos.append(TotalPagamentoFechamento(forma, vendido, devolvido, liquido, tuple(detalhes)))

    movimentos: list[tuple[str, SangriaCaixa | SuprimentoCaixa]] = [
        ('Reforço', item) for item in reforcos
    ]
    movimentos.extend(('Sangria', item) for item in sangrias)
    movimentos.sort(key=lambda entrada: entrada[1].criada_em)
    return ExtratoFechamento(
        pagamentos=tuple(pagamentos),
        vendas_dinheiro=vendidos.get(('DINHEIRO', ''), zero),
        devolucoes_dinheiro=devolvidos.get(('DINHEIRO', ''), zero),
        reforcos=sum((item.valor for tipo, item in movimentos if tipo == 'Reforço'), zero),
        sangrias=sum((item.valor for tipo, item in movimentos if tipo == 'Sangria'), zero),
        movimentos=tuple(movimentos),
    )


@dataclass(frozen=True)
class FechamentoCaixaNoMes:
    id: int
    fechada_em: datetime
    fundo_inicial: Decimal
    vendas_dinheiro: Decimal
    restituicoes: Decimal
    reforcos: Decimal
    sangrias: Decimal
    esperado: Decimal
    contado: Decimal
    diferenca: Decimal
    justificativa: str


@dataclass(frozen=True)
class ResumoCaixaMensal:
    fechamentos: tuple[FechamentoCaixaNoMes, ...]
    sessoes_pendentes: tuple[int, ...]
    vendas_dinheiro: Decimal
    restituicoes: Decimal
    reforcos: Decimal
    sangrias: Decimal
    esperado: Decimal
    contado: Decimal
    diferenca: Decimal


def resumo_caixa_mensal(inicio: date, fim: date) -> ResumoCaixaMensal:
    registros = FechamentoCaixa.objects.filter(
        fechada_em__date__range=(inicio, fim),
    ).select_related('sessao').order_by('fechada_em', 'pk')
    fechamentos = []
    for registro in registros:
        extrato = extrato_fechamento(registro.sessao, registro)
        fechamentos.append(FechamentoCaixaNoMes(
            id=registro.pk,
            fechada_em=registro.fechada_em,
            fundo_inicial=registro.sessao.fundo_inicial,
            vendas_dinheiro=extrato.vendas_dinheiro,
            restituicoes=extrato.devolucoes_dinheiro,
            reforcos=extrato.reforcos,
            sangrias=extrato.sangrias,
            esperado=registro.dinheiro_esperado,
            contado=registro.dinheiro_contado,
            diferenca=registro.diferenca,
            justificativa=registro.justificativa,
        ))

    pendentes = SessaoCaixa.objects.filter(aberta_em__date__lte=fim).filter(
        Q(fechamento__fechada_em__date__gt=fim)
        | Q(fechamento__isnull=True, aberta=True),
    ).order_by('pk').values_list('pk', flat=True)
    zero = Decimal('0.00')
    return ResumoCaixaMensal(
        fechamentos=tuple(fechamentos),
        sessoes_pendentes=tuple(pendentes),
        vendas_dinheiro=sum((item.vendas_dinheiro for item in fechamentos), zero),
        restituicoes=sum((item.restituicoes for item in fechamentos), zero),
        reforcos=sum((item.reforcos for item in fechamentos), zero),
        sangrias=sum((item.sangrias for item in fechamentos), zero),
        esperado=sum((item.esperado for item in fechamentos), zero),
        contado=sum((item.contado for item in fechamentos), zero),
        diferenca=sum((item.diferenca for item in fechamentos), zero),
    )


class CaixaQueryError(ValueError):
    """Filter parameters are not valid for Caixa history."""


@dataclass(frozen=True)
class HistoricoCaixaFilters:
    tipo: str = ""
    motivo: str = ""
    data_inicio: date | None = None
    data_fim: date | None = None

    def as_query_string(self) -> str:
        values: dict[str, str] = {}
        if self.tipo:
            values["tipo"] = self.tipo
        if self.motivo:
            values["motivo"] = self.motivo
        if self.data_inicio:
            values["data_inicio"] = self.data_inicio.isoformat()
        if self.data_fim:
            values["data_fim"] = self.data_fim.isoformat()
        return urlencode(values)


def _parse_filter_date(value: str, field: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise CaixaQueryError(f"Informe uma data válida em {field}.") from error


def parse_historico_filters(params) -> HistoricoCaixaFilters:
    tipo = params.get("tipo", "").strip().upper()
    if tipo not in HISTORY_TYPES:
        raise CaixaQueryError("Selecione um tipo de operação válido.")
    data_inicio = _parse_filter_date(params.get("data_inicio", ""), "data inicial")
    data_fim = _parse_filter_date(params.get("data_fim", ""), "data final")
    if data_inicio and data_fim and data_inicio > data_fim:
        raise CaixaQueryError("A data inicial não pode ser posterior à data final.")
    return HistoricoCaixaFilters(
        tipo=tipo,
        motivo=params.get("motivo", "").strip(),
        data_inicio=data_inicio,
        data_fim=data_fim,
    )


def _history_rows(
    queryset: QuerySet,
    *,
    kind: str,
    value_field: str,
    reference_prefix: str,
    link_id_field: str | None = None,
    amount_sign: int = 1,
) -> QuerySet:
    reference = Concat(
        Value(reference_prefix),
        Cast(F(link_id_field or "pk"), output_field=CharField()),
        output_field=CharField(),
    )
    link_id = F(link_id_field) if link_id_field else Value(
        0, output_field=BigIntegerField(),
    )
    display_name = Case(
        When(
            responsavel__first_name="",
            responsavel__last_name="",
            then=F("responsavel__username"),
        ),
        default=Concat(
            F("responsavel__first_name"),
            Value(" "),
            F("responsavel__last_name"),
            output_field=CharField(),
        ),
        output_field=CharField(),
    )
    return queryset.order_by().annotate(
        tipo=Value(kind, output_field=CharField()),
        quantia=ExpressionWrapper(
            F(value_field) * Value(amount_sign),
            output_field=DecimalField(max_digits=12, decimal_places=2),
        ),
        responsavel_nome=display_name,
        referencia=reference,
        link_id=link_id,
    ).values(
        "id",
        "criada_em",
        "tipo",
        "quantia",
        "motivo",
        "responsavel_nome",
        "referencia",
        "link_id",
    )


def _filter_history_rows(queryset: QuerySet, filters: HistoricoCaixaFilters) -> QuerySet:
    if filters.motivo:
        queryset = queryset.filter(motivo__icontains=filters.motivo)
    if filters.data_inicio:
        queryset = queryset.filter(criada_em__date__gte=filters.data_inicio)
    if filters.data_fim:
        queryset = queryset.filter(criada_em__date__lte=filters.data_fim)
    return queryset


def historico_sessao(
    sessao: SessaoCaixa | None, params,
) -> tuple[Page, HistoricoCaixaFilters]:
    filters = parse_historico_filters(params)
    if sessao:
        receipt_rows = _history_rows(
            RecebimentoVenda.objects.filter(sessao=sessao),
            kind="RECEBIMENTO",
            value_field="valor_total",
            reference_prefix="Venda #",
            link_id_field="venda_id",
        )
        exchange_rows = _history_rows(
            RecebimentoTroca.objects.filter(sessao=sessao),
            kind="TROCA",
            value_field="valor_total",
            reference_prefix="Venda #",
            link_id_field="troca__venda_id",
        )
        exchange_refund_rows = _history_rows(
            RestituicaoTroca.objects.filter(sessao=sessao),
            kind="RESTITUICAO",
            value_field="valor_total",
            reference_prefix="Venda #",
            link_id_field="troca__venda_id",
            amount_sign=-1,
        )
        supply_rows = _history_rows(
            SuprimentoCaixa.objects.filter(sessao=sessao),
            kind="SUPRIMENTO",
            value_field="valor",
            reference_prefix="Suprimento #",
        )
        withdrawal_rows = _history_rows(
            SangriaCaixa.objects.filter(sessao=sessao),
            kind="SANGRIA",
            value_field="valor",
            reference_prefix="Sangria #",
        )
        rows_by_type = {
            "RECEBIMENTO": _filter_history_rows(receipt_rows, filters),
            "TROCA": _filter_history_rows(exchange_rows, filters),
            "RESTITUICAO": _filter_history_rows(exchange_refund_rows, filters),
            "SUPRIMENTO": _filter_history_rows(supply_rows, filters),
            "SANGRIA": _filter_history_rows(withdrawal_rows, filters),
        }
        if filters.tipo:
            rows = rows_by_type[filters.tipo].order_by("-criada_em", "-id")
        else:
            rows = (
                rows_by_type["RECEBIMENTO"]
                .union(
                    rows_by_type["TROCA"],
                    rows_by_type["RESTITUICAO"],
                    rows_by_type["SUPRIMENTO"],
                    rows_by_type["SANGRIA"],
                    all=True,
                )
                .order_by("-criada_em", "-id", "tipo")
            )
    else:
        rows = []
    page = Paginator(rows, HISTORY_PER_PAGE).get_page(params.get("page", "1"))
    return page, filters
