# PIN de pré-cadastro: a oficina define um PIN de 6 dígitos no cadastro de
# balcão; o cliente entra no app com documento + PIN. A coluna no banco de
# produção vem da migration SQL 0013 do RevisaCar (backend/sql/migrations);
# esta aqui mantém o Django (e os testes) em sincronia com o model.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("customer_api", "0006_oficinas_e_orcamentos"),
    ]

    operations = [
        migrations.AddField(
            model_name="customer",
            name="pin_hash",
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
    ]
