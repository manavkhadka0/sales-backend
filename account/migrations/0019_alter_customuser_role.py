from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("account", "0018_alter_customuser_role"),
    ]

    operations = [
        migrations.AlterField(
            model_name="customuser",
            name="role",
            field=models.CharField(
                choices=[
                    ("SuperAdmin", "Super Admin"),
                    ("Distributor", "Distributor"),
                    ("Franchise", "Franchise"),
                    ("SalesPerson", "Sales Person"),
                    ("Offline_SalesPerson", "Offline Sales Person"),
                    ("Treatment Staff", "Treatment Staff"),
                    ("YDM_Logistics", "YDM Logistics"),
                    ("YDM_Rider", "YDM Rider"),
                    ("YDM_Operator", "YDM Operator"),
                    ("Packaging", "Packaging"),
                    ("InventorySupervisor", "Inventory Supervisor"),
                    ("OrderSupervisor", "Order Supervisor"),
                    ("Others", "Others"),
                ],
                max_length=20,
            ),
        ),
    ]
