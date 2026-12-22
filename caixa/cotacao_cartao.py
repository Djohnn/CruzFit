"""Cotação de teste para as taxas Ton confirmadas até 4x."""

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

VERSAO_TABELA_TON = 'ton-2026-12-21-ate-4x'
CENTAVO = Decimal('0.01')
PONTOS_BASE = Decimal('10000')
TAXAS_TON = {
    'mastercard': {'debito': (169,), 'credito': (386, 986, 1124, 1259)},
    'elo': {'debito': (298,), 'credito': (515, 1130, 1268, 1403)},
    'amex': {'debito': (298,), 'credito': (515, 1130, 1268, 1403)},
}


class CotacaoCartaoInvalida(ValueError):
    """A condição solicitada não está disponível na tabela."""


@dataclass(frozen=True)
class CotacaoCartao:
    versao_tabela: str
    taxa_pontos_base: int
    base: Decimal
    bruto: Decimal
    acrescimo: Decimal
    taxa_estimada: Decimal
    liquido_estimado: Decimal
    parcelas: tuple[Decimal, ...]


def cotar_cartao(
    *, valor: object, bandeira: str, modalidade: str, parcelas: int, politica: str,
) -> CotacaoCartao:
    taxas = TAXAS_TON.get(bandeira, {}).get(modalidade, ())
    if isinstance(parcelas, bool) or not isinstance(parcelas, int) or not 1 <= parcelas <= len(taxas):
        raise CotacaoCartaoInvalida('Selecione uma bandeira, modalidade e quantidade de parcelas disponíveis.')
    if politica not in {'loja', 'repasse'}:
        raise CotacaoCartaoInvalida('Selecione quem assume a taxa.')
    try:
        texto = str(valor).strip()
        if re.fullmatch(r'[0-9]{1,3}(?:\.[0-9]{3})+,[0-9]{1,2}', texto):
            texto = texto.replace('.', '')
        if not re.fullmatch(r'[0-9]+(?:[,.][0-9]{1,2})?', texto):
            raise InvalidOperation
        base = Decimal(texto.replace(',', '.'))
        if not base.is_finite() or not Decimal('0') < base <= Decimal('99999999.99'):
            raise InvalidOperation
        if base != base.quantize(CENTAVO):
            raise InvalidOperation
        base = base.quantize(CENTAVO)
    except InvalidOperation as error:
        raise CotacaoCartaoInvalida('Informe um valor positivo com até duas casas decimais.') from error

    pontos = taxas[parcelas - 1]
    taxa = Decimal(pontos) / PONTOS_BASE
    bruto = (
        (base / (1 - taxa)).quantize(CENTAVO, rounding=ROUND_HALF_UP)
        if politica == 'repasse'
        else base
    )
    tarifa = (bruto * taxa).quantize(CENTAVO, rounding=ROUND_HALF_UP)
    liquido = bruto - tarifa
    if politica == 'repasse' and liquido != base:
        raise CotacaoCartaoInvalida('Não foi possível preservar o valor líquido com essa condição.')
    valor_parcela, resto = divmod(int(bruto / CENTAVO), parcelas)
    if valor_parcela == 0:
        raise CotacaoCartaoInvalida('O valor é muito baixo para essa quantidade de parcelas.')
    distribuicao = tuple(
        (valor_parcela + (indice < resto)) * CENTAVO for indice in range(parcelas)
    )
    return CotacaoCartao(
        versao_tabela=VERSAO_TABELA_TON, taxa_pontos_base=pontos, base=base, bruto=bruto,
        acrescimo=bruto - base, taxa_estimada=tarifa, liquido_estimado=liquido, parcelas=distribuicao,
    )
