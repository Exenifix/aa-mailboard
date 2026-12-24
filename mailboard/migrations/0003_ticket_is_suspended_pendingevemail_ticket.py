# Generated manually for CSPA suspension support

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("mailboard", "0002_alter_general_options_ticket_is_locked_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="ticket",
            name="is_suspended",
            field=models.BooleanField(
                default=False,
                editable=False,
                help_text=(
                    "Suspended tickets cannot have messages sent to the client "
                    "(only internal notes may be added). This is set automatically "
                    "when a mail fails because the recipient requires a CSPA charge."
                ),
            ),
        ),
        migrations.AddField(
            model_name="pendingevemail",
            name="ticket",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="pending_eve_mails",
                to="mailboard.ticket",
            ),
        ),
    ]
