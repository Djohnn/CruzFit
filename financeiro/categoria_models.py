"""Catalog model for payable-account categories.

``ContaPagar.categoria`` intentionally remains a string: old obligations are
historical snapshots and must not be rewritten when this catalog is introduced.
"""

from django.db import models


class CategoriaContaPagar(models.Model):
    """Reusable category name for new payable accounts."""

    nome = models.CharField(max_length=80)
    nome_normalizado = models.CharField(max_length=80, unique=True, editable=False)
    criada_em = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('nome', 'pk')
        verbose_name = 'categoria de conta a pagar'
        verbose_name_plural = 'categorias de contas a pagar'

    def __str__(self) -> str:
        return self.nome
