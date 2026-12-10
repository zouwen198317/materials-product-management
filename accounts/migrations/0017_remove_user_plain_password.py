from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('accounts', '0016_improvementsuggestionreply')]

    operations = [migrations.RemoveField(model_name='user', name='plain_password')]
