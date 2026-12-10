from django.conf import settings
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('financeiro', '0007_estorno_pix_troca'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ContaPagarRecorrente',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('descricao', models.CharField(max_length=160)),
                ('categoria', models.CharField(max_length=80)),
                ('valor', models.DecimalField(decimal_places=2, max_digits=14)),
                ('primeiro_vencimento', models.DateField()),
                ('fim_contrato', models.DateField()),
                ('dia_vencimento', models.PositiveSmallIntegerField()),
                ('motivo', models.CharField(max_length=500)),
                ('chave_idempotencia', models.CharField(max_length=64, unique=True)),
                ('assinatura', models.CharField(max_length=64)),
                ('criada_em', models.DateTimeField(auto_now_add=True)),
                ('responsavel', models.ForeignKey(on_delete=models.deletion.PROTECT, related_name='contas_pagar_recorrentes_criadas', to=settings.AUTH_USER_MODEL)),
            ],
            options={'ordering': ('primeiro_vencimento', 'criada_em', 'pk')},
        ),
        migrations.AddField(
            model_name='contapagar',
            name='recorrencia',
            field=models.ForeignKey(blank=True, null=True, on_delete=models.deletion.PROTECT, related_name='contas', to='financeiro.contapagarrecorrente'),
        ),
        migrations.AddConstraint(
            model_name='contapagarrecorrente',
            constraint=models.CheckConstraint(check=models.Q(('valor__gt', 0)), name='financeiro_conta_pagar_recorrente_valor_positivo'),
        ),
        migrations.AddConstraint(
            model_name='contapagarrecorrente',
            constraint=models.CheckConstraint(check=models.Q(('dia_vencimento__gte', 1), ('dia_vencimento__lte', 31)), name='financeiro_conta_pagar_recorrente_dia_valido'),
        ),
    ]
