import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    # 0007 already deleted rows with a NULL user, so no default is needed.

    dependencies = [
        ("integrations", "0008_connectedaccount_insight_refresh_expires_at_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name="connectedaccount",
            name="user",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="connected_accounts",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
