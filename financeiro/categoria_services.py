"""Service boundary for the payable-category catalog."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from time import sleep
from typing import Any

from django.db import IntegrityError, OperationalError, transaction

from .categoria_models import CategoriaContaPagar
from .models import EventoAuditoriaFinanceiro
from .services import (
    CONTA_PAGAR_MAX_ATTEMPTS,
    FinanceOperationError,
    _is_recoverable_sqlite_lock,
    _require_manager,
)


class CategoriaContaPagarOcupada(FinanceOperationError):
    """O banco ainda está ocupado depois das tentativas de gravação."""


@dataclass(frozen=True)
class CategoriaContaPagarResult:
    categoria: CategoriaContaPagar
    created: bool


def _text(value: object, label: str, limit: int) -> str:
    result = str(value or '').strip()
    if not result or len(result) > limit:
        raise FinanceOperationError(f'Informe {label} com até {limit} caracteres.')
    return result


def _key(value: object) -> str:
    return _text(value, 'uma chave de operação', 64)


def _signature(actor: Any, name: str, reason: str) -> str:
    payload = ['CRIAR_CATEGORIA_CONTA_PAGAR', actor.pk, name, reason]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8'),
    ).hexdigest()


def criar_categoria_conta_pagar(
    *,
    actor: Any,
    name: object,
    reason: object,
    idempotency_key: object,
) -> CategoriaContaPagarResult:
    """Create or replay a category, deduplicating names with ``casefold``."""
    _require_manager(actor)
    normalized_name = _text(name, 'uma categoria', 80)
    normalized_key = normalized_name.casefold()
    normalized_reason = _text(reason, 'um motivo', 500)
    key = _key(idempotency_key)
    signature = _signature(actor, normalized_name, normalized_reason)

    for attempt in range(CONTA_PAGAR_MAX_ATTEMPTS):
        try:
            return _save_category(actor, normalized_name, normalized_key, normalized_reason, key, signature)
        except OperationalError as error:
            if not _is_recoverable_sqlite_lock(error):
                raise
            if attempt + 1 == CONTA_PAGAR_MAX_ATTEMPTS:
                raise CategoriaContaPagarOcupada(
                    'O catálogo está ocupado. Tente salvar a categoria novamente.',
                ) from error
            sleep(0.01 * (attempt + 1))
    raise AssertionError('Cadastro de categoria terminou sem resultado.')


def _save_category(
    actor: Any, normalized_name: str, normalized_key: str, normalized_reason: str, key: str, signature: str,
) -> CategoriaContaPagarResult:
    existing_audit = EventoAuditoriaFinanceiro.objects.filter(
        chave_idempotencia=key,
    ).first()
    if existing_audit:
        if existing_audit.assinatura != signature:
            raise FinanceOperationError(
                'Essa chave de operação já foi usada com outros dados.',
            )
        category_id = existing_audit.dados.get('categoria_id')
        category = CategoriaContaPagar.objects.get(pk=category_id)
        return CategoriaContaPagarResult(category, created=False)

    try:
        with transaction.atomic():
            category, created = CategoriaContaPagar.objects.get_or_create(
                nome_normalizado=normalized_key,
                defaults={'nome': normalized_name},
            )
            EventoAuditoriaFinanceiro.objects.create(
                acao='CRIAR_CATEGORIA_CONTA_PAGAR',
                responsavel=actor,
                motivo=normalized_reason,
                chave_idempotencia=key,
                assinatura=signature,
                dados={'categoria_id': category.pk, 'nome': category.nome},
            )
    except IntegrityError as error:
        existing_audit = EventoAuditoriaFinanceiro.objects.filter(
            chave_idempotencia=key,
        ).first()
        if existing_audit is None:
            raise
        if existing_audit.assinatura != signature:
            raise FinanceOperationError(
                'Essa chave de operação já foi usada com outros dados.',
            ) from error
        category = CategoriaContaPagar.objects.get(
            pk=existing_audit.dados['categoria_id'],
        )
        return CategoriaContaPagarResult(category, created=False)
    return CategoriaContaPagarResult(category, created=created)
