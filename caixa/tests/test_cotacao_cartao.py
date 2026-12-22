from decimal import Decimal
from unittest import TestCase

from caixa.cotacao_cartao import CotacaoCartaoInvalida, cotar_cartao


class CotacaoCartaoTests(TestCase):
    def test_taxas_confirmadas_nas_duas_politicas(self):
        for bandeira, taxas in (
            ('mastercard', (169, 386, 986, 1124, 1259)),
            ('elo', (298, 515, 1130, 1268, 1403)),
            ('amex', (298, 515, 1130, 1268, 1403)),
        ):
            for indice, taxa in enumerate(taxas):
                modalidade = 'debito' if indice == 0 else 'credito'
                for politica in ('loja', 'repasse'):
                    with self.subTest(bandeira=bandeira, modalidade=modalidade, indice=indice, politica=politica):
                        cotacao = cotar_cartao(
                            valor='100,00', bandeira=bandeira, modalidade=modalidade,
                            parcelas=max(1, indice), politica=politica,
                        )
                        self.assertEqual(cotacao.taxa_pontos_base, taxa)
                        self.assertEqual(sum(cotacao.parcelas), cotacao.bruto)
                        self.assertEqual(cotacao.bruto - cotacao.taxa_estimada, cotacao.liquido_estimado)
                        if politica == 'repasse':
                            self.assertEqual(cotacao.liquido_estimado, Decimal('100.00'))
                        else:
                            self.assertEqual(cotacao.bruto, Decimal('100.00'))
                            self.assertEqual(cotacao.acrescimo, Decimal('0.00'))

    def test_exemplos_de_repasse_e_distribuicao_de_centavos(self):
        for bandeira, bruto, primeira, seguintes in (
            ('mastercard', '112.66', '37.56', '37.55'),
            ('elo', '114.52', '38.18', '38.17'),
            ('amex', '114.52', '38.18', '38.17'),
        ):
            with self.subTest(bandeira=bandeira):
                cotacao = cotar_cartao(
                    valor='100.00', bandeira=bandeira, modalidade='credito',
                    parcelas=3, politica='repasse',
                )
                self.assertEqual(cotacao.bruto, Decimal(bruto))
                self.assertEqual(cotacao.parcelas, (Decimal(primeira), Decimal(seguintes), Decimal(seguintes)))

    def test_recusa_condicao_nao_habilitada_ou_valor_invalido(self):
        dados = {
            'valor': '100.00', 'bandeira': 'mastercard', 'modalidade': 'credito',
            'parcelas': 3, 'politica': 'repasse',
        }
        for alteracao in (
            {'bandeira': 'visa'}, {'parcelas': 5}, {'parcelas': True},
            {'modalidade': 'debito'}, {'modalidade': 'pix'}, {'politica': ''},
            {'valor': 'NaN'}, {'valor': '-1.00'}, {'valor': '0.001'}, {'valor': '0.01'},
            {'valor': '1e3'}, {'valor': '1_000'}, {'valor': '30.00,00'}, {'valor': '3,000.00'},
        ):
            with self.subTest(alteracao=alteracao), self.assertRaises(CotacaoCartaoInvalida):
                cotar_cartao(**(dados | alteracao))

    def test_valor_brasileiro_com_milhar(self):
        for valor, esperado in (('3.000,00', '3000.00'), ('1.234.567,89', '1234567.89')):
            with self.subTest(valor=valor):
                cotacao = cotar_cartao(
                    valor=valor, bandeira='mastercard', modalidade='credito',
                    parcelas=3, politica='repasse',
                )
                self.assertEqual(cotacao.base, Decimal(esperado))
                self.assertEqual(cotacao.liquido_estimado, Decimal(esperado))
