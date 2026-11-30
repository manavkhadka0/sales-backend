# Generated manually

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('sales', '0101_alter_order_order_status'),
    ]

    operations = [
        migrations.AlterField(
            model_name='order',
            name='order_status',
            field=models.CharField(choices=[('Pending', 'Pending'), ('Processing', 'Processing'), ('Verified', 'Verified'), ('Confirmed', 'Confirmed'), ('Sent to Dash', 'Sent to Dash'), ('Sent to YDM', 'Sent to YDM'), ('Sent to Daraz', 'Sent to Daraz'), ('Sent to PicknDrop', 'Sent to PicknDrop'), ('Sent to Pathao', 'Sent to Pathao'), ('Delivered', 'Delivered'), ('Indrive', 'Indrive'), ('Cancelled', 'Cancelled'), ('Returned By Customer', 'Returned By Customer'), ('Returned By Dash', 'Returned By Dash'), ('Returned By YDM', 'Returned By YDM'), ('Returned By PicknDrop', 'Returned By PicknDrop'), ('Returned By Pathao', 'Returned By Pathao'), ('Returned By Daraz', 'Returned By Daraz'), ('Return Pending', 'Return Pending'), ('Out For Delivery', 'Out For Delivery'), ('Rescheduled', 'Rescheduled')], default='Pending', max_length=255),
        ),
    ]
