from django.db import migrations


LEGAL_COMPANY_NAME = "SAMRUDDHI COLLECTIONS FZC LLC"
REGISTERED_ADDRESS = "BC-894413, 26th Floor, Amber Gem Tower, Ajman, United Arab Emirates"

# Leftover from a prior tenant of this codebase (India-based), same class of bug
# as the AED/INR currency and WhatsApp country-code fixes already made.
STALE_ADDRESS = "Aluva - Perumbavoor KSRTC Road, Valiyyaveettil Building\r\n683105 Aluva KL\r\nIndia"


def set_legal_identity(apps, schema_editor):
    SiteSettings = apps.get_model("core", "SiteSettings")
    SiteSettings.objects.filter(pk=1).update(
        legal_company_name=LEGAL_COMPANY_NAME,
        address=REGISTERED_ADDRESS,
    )


def revert_legal_identity(apps, schema_editor):
    SiteSettings = apps.get_model("core", "SiteSettings")
    SiteSettings.objects.filter(pk=1, legal_company_name=LEGAL_COMPANY_NAME).update(
        legal_company_name="",
        address=STALE_ADDRESS,
    )


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0030_add_legal_company_name"),
    ]

    operations = [
        migrations.RunPython(set_legal_identity, revert_legal_identity),
    ]
