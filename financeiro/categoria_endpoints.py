"""HTTP endpoint kept separate so the existing finance view stays stable."""

from __future__ import annotations

import json
import uuid

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST

from .categoria_services import CategoriaContaPagarOcupada, criar_categoria_conta_pagar
from .services import FinanceOperationError


@login_required(login_url='login')
@csrf_protect
@require_POST
def cadastrar_categoria_conta_pagar(request: HttpRequest) -> JsonResponse:
    """Create a category for the manager-only quick-create modal."""
    if not (
        request.user.is_active
        and (request.user.is_superuser or getattr(request.user, 'cargo', '') == 'G')
    ):
        return JsonResponse(
            {'error': 'Apenas o gerente ativo pode operar o Financeiro.'},
            status=403,
        )
    try:
        if request.content_type == 'application/json':
            payload = json.loads(request.body or '{}')
            if not isinstance(payload, dict):
                raise ValueError('O corpo JSON precisa ser um objeto.')
        else:
            payload = request.POST
        result = criar_categoria_conta_pagar(
            actor=request.user,
            name=payload.get('nome', payload.get('name', '')),
            reason=payload.get(
                'motivo',
                'Cadastro rápido de categoria de conta a pagar',
            ),
            idempotency_key=payload.get('chave_idempotencia', ''),
        )
    except CategoriaContaPagarOcupada as error:
        return JsonResponse({'error': str(error)}, status=409)
    except (
        FinanceOperationError,
        ValueError,
        TypeError,
        json.JSONDecodeError,
    ) as error:
        return JsonResponse({'error': str(error)}, status=400)
    return JsonResponse(
        {
            'id': result.categoria.pk,
            'nome': result.categoria.nome,
            'created': result.created,
            'proxima_chave': uuid.uuid4().hex,
        },
        status=201 if result.created else 200,
    )
