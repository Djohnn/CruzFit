from django.db import migrations, models


def seed_payable_categories(apps, schema_editor):
    ContaPagar = apps.get_model('financeiro', 'ContaPagar')
    Categoria = apps.get_model('financeiro', 'CategoriaContaPagar')
    seen = set()
    names = (
        ContaPagar.objects.exclude(categoria='')
        .values_list('categoria', flat=True)
        .order_by('pk')
    )
    for raw_name in names:
        name = raw_name.strip()
        normalized = name.casefold()
        if name and normalized not in seen:
            Categoria.objects.get_or_create(
                nome_normalizado=normalized,
                defaults={'nome': name},
            )
            seen.add(normalized)
    for name in ('Aluguel', 'Água', 'Luz'):
        normalized = name.casefold()
        if normalized not in seen:
            Categoria.objects.get_or_create(
                nome_normalizado=normalized,
                defaults={'nome': name},
            )


class Migration(migrations.Migration):
    dependencies = [
        # The recurring-payables migration occupies 0008 in this sprint.
        ('financeiro', '0008_recorrencia'),
    ]

    operations = [
        migrations.CreateModel(
            name='CategoriaContaPagar',
            fields=[
                (
                    'id',
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name='ID',
                    ),
                ),
                ('nome', models.CharField(max_length=80)),
                (
                    'nome_normalizado',
                    models.CharField(editable=False, max_length=80, unique=True),
                ),
                ('criada_em', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'verbose_name': 'categoria de conta a pagar',
                'verbose_name_plural': 'categorias de contas a pagar',
                'ordering': ('nome', 'pk'),
            },
        ),
        migrations.RunPython(seed_payable_categories, migrations.RunPython.noop),
    ]
