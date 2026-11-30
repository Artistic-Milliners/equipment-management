import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0032_issueescalation_reassignment'),
    ]

    operations = [
        migrations.AlterField(
            model_name='machineissue',
            name='error_department',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, to='core.department'),
        ),
        migrations.AddField(
            model_name='machineissue',
            name='accepted_by',
            field=models.ForeignKey(blank=True, help_text='Engineer who accepted an untagged complaint for their department', null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='accepted_issues', to='core.employee'),
        ),
        migrations.AddField(
            model_name='machineissue',
            name='accepted_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
