from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0010_user_anonymized_at")]
    operations = [
        migrations.AddField(model_name="user", name="notifications_enabled", field=models.BooleanField(default=False)),
        migrations.AddField(model_name="user", name="notifications_consented_at", field=models.DateTimeField(null=True, blank=True)),
        migrations.AddField(model_name="user", name="notifications_revoked_at", field=models.DateTimeField(null=True, blank=True)),
    ]
