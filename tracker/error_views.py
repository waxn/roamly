"""Error views that live outside views.py.

`csrf_failure` is Django's CSRF_FAILURE_VIEW. Without it a rejected form showed
Django's bare yellow "Forbidden (403) CSRF verification failed" page, which
looks like the app broke. It renders the shared `_error.html` like the other
error pages, and answers JSON to API calls so `roamlyFetch` can show the real
reason instead of a generic "not allowed".
"""
from django.http import HttpResponseForbidden, JsonResponse
from django.template.loader import render_to_string

CSRF_TITLE = 'This page has expired'
CSRF_MESSAGE = ('Your browser sent an outdated or missing security token, usually because the page '
                'was open a long time or cookies are blocked. Go back, reload the page and try again.')
CSRF_API_ERROR = 'Your session security token has expired. Reload the page and try again.'


def _wants_json(request):
    accept = request.headers.get('Accept', '')
    return (request.path.startswith('/api/')
            or 'application/json' in accept
            or request.headers.get('Content-Type', '').startswith('application/json'))


def csrf_failure(request, reason=''):
    if _wants_json(request):
        return JsonResponse({'error': CSRF_API_ERROR}, status=403)
    try:
        authed = request.user.is_authenticated
    except Exception:
        # Same fallback as views._error_page: never let the error page itself fail.
        authed = False
    # Rendered without the request, like views._error_page, so no context
    # processor touches the session or database.
    html = render_to_string('tracker/_error.html', {
        'code': 403, 'title': CSRF_TITLE, 'message': CSRF_MESSAGE,
        'home_url': '/map/' if authed else '/',
        'home_label': 'back to the map' if authed else 'back home',
    })
    return HttpResponseForbidden(html)
