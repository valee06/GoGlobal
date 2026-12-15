from django import template
from accounts.analytics import page_data

register = template.Library()


@register.simple_tag(takes_context=True)
def metrika_data(context):
    request = context.get("request")
    return page_data(request) if request is not None else None
