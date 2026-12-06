"""Close questionnaire (QUAN) data collection now, on the PI's instruction (apps/sampling/closure.py).

    manage.py close_quan_collection --by <pi username> --reason "..." [--preview]

Takes every case whose questionnaire was not submitted off its RA's list, and from then on refuses new introductions,
first links, Reserve activations, assignments and RA-filled questionnaires. Respondents already holding a link can
still finish. Once only.
"""

from django.core.management.base import BaseCommand, CommandError

from apps.accounts.models import User
from apps.sampling.closure import close_collection


class Command(BaseCommand):
    help = "Close questionnaire data collection now (PI only, once)."

    def add_arguments(self, parser):
        parser.add_argument("--by", required=True, help="The PI's username")
        parser.add_argument("--reason", required=True)
        parser.add_argument("--preview", action="store_true", help="Show what would change; change nothing")

    def handle(self, *args, **opts):
        user = User.objects.filter(username=opts["by"]).first()
        if user is None:
            raise CommandError(f"No user {opts['by']!r}.")
        try:
            result = close_collection(user=user, reason=opts["reason"], preview=opts["preview"])
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        verb = "Would take" if opts["preview"] else "Closed. Took"
        self.stdout.write(f"{verb} {result['unassigned']} cases off the RAs' lists: {result['by_ra']}")
