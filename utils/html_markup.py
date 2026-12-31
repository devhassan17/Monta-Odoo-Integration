# -*- coding: utf-8 -*-
"""
Safe markupsafe.Markup import for Odoo 18 message_post() HTML bodies.

In Odoo 18, message_post(body=...) escapes plain str values, rendering raw
"<br/>", "<p>", "<strong>", etc. as literal text. Passing a markupsafe.Markup
object built with .format(...) keeps literal HTML tags intact while escaping
every interpolated dynamic value (e.g. customer names containing "<b>").

Falls back to a compatible Markup subclass only when running pure-Python unit
tests outside an Odoo environment where markupsafe is not installed.
"""
try:
    from markupsafe import Markup
except ImportError:  # pragma: no cover - pure-Python local test fallback
    from html import escape as _html_escape

    class Markup(str):
        def format(self, *args, **kwargs):
            esc_args = [
                a if isinstance(a, Markup) else _html_escape(str(a))
                for a in args
            ]
            esc_kwargs = {
                k: (v if isinstance(v, Markup) else _html_escape(str(v)))
                for k, v in kwargs.items()
            }
            return Markup(super().format(*esc_args, **esc_kwargs))

        def __mod__(self, args):
            if isinstance(args, tuple):
                args = tuple(
                    a if isinstance(a, Markup) else _html_escape(str(a))
                    for a in args
                )
            elif isinstance(args, dict):
                args = {
                    k: (v if isinstance(v, Markup) else _html_escape(str(v)))
                    for k, v in args.items()
                }
            else:
                args = args if isinstance(args, Markup) else _html_escape(str(args))
            return Markup(super().__mod__(args))

        def __add__(self, other):
            if isinstance(other, Markup):
                return Markup(str.__add__(self, other))
            return Markup(str.__add__(self, _html_escape(str(other))))

        def __radd__(self, other):
            if isinstance(other, Markup):
                return Markup(str.__add__(other, self))
            return Markup(str.__add__(_html_escape(str(other)), self))

        def join(self, iterable):
            parts = [
                item if isinstance(item, Markup) else _html_escape(str(item))
                for item in iterable
            ]
            return Markup(super().join(parts))

