from django.db import migrations

UAE_EMIRATES = [
    "Abu Dhabi",
    "Dubai",
    "Sharjah",
    "Ajman",
    "Umm Al Quwain",
    "Ras Al Khaimah",
    "Fujairah",
]


def switch_to_emirates(apps, schema_editor):
    State = apps.get_model("core", "State")
    State.objects.exclude(name__in=UAE_EMIRATES).update(is_active=False)
    for name in UAE_EMIRATES:
        State.objects.update_or_create(name=name, defaults={"is_active": True})


def revert_to_states(apps, schema_editor):
    State = apps.get_model("core", "State")
    State.objects.filter(name__in=UAE_EMIRATES).update(is_active=False)
    State.objects.exclude(name__in=UAE_EMIRATES).update(is_active=True)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0032_add_dashboard_ip_restriction_toggle"),
    ]

    operations = [
        migrations.RunPython(switch_to_emirates, revert_to_states),
    ]
