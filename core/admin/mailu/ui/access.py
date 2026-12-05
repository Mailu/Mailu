from mailu import models
from mailu.ui import forms

import flask
import flask_login
import functools


def permissions_wrapper(handler):
    """ Decorator that produces a decorator for checking permissions.
    """
    def callback(function, args, kwargs, dargs, dkwargs):
        authorized = handler(args, kwargs, *dargs, **dkwargs)
        if not authorized:
            flask.abort(403)
        elif type(authorized) is int:
            flask.abort(authorized)
        else:
            return function(*args, **kwargs)
    # If the handler has no argument, declare a
    # simple decorator, otherwise declare a nested decorator
    # There are at least two mandatory arguments
    if handler.__code__.co_argcount > 2:
        def decorator(*dargs, **dkwargs):
            def inner(function):
                @functools.wraps(function)
                def wrapper(*args, **kwargs):
                    return callback(function, args, kwargs, dargs, dkwargs)
                wrapper._audit_permissions = handler, dargs
                return flask_login.login_required(wrapper)
            return inner
    else:
        def decorator(function):
            @functools.wraps(function)
            def wrapper(*args, **kwargs):
                return callback(function, args, kwargs, (), {})
            wrapper._audit_permissions = handler, []
            return flask_login.login_required(wrapper)
    return decorator


@permissions_wrapper
def global_admin(args, kwargs):
    """ The view is only available to global administrators.
    """
    return flask_login.current_user.global_admin


@permissions_wrapper
def spam_admin(args, kwargs):
    """Shared spam settings are editable by global or domain administrators."""
    user = flask_login.current_user
    return user.global_admin or bool(user.get_managed_domains())


def _can_manage_user(actor, target):
    """ Whether ``actor`` may manage the account of ``target`` (a User).

    Global admins may manage anyone, and any user may manage themselves.
    Otherwise a (domain) manager may only manage a target that does not
    outrank them: the target must not be a global admin, and every domain the
    target manages must also be managed by the actor. Without this, a manager
    of a domain could reset the password of -- or mint an API token for -- a
    global admin (or a manager of another domain) who merely owns a mailbox in
    the managed domain, taking over that privileged account (#2685).
    """
    if actor.global_admin or target.email == actor.email:
        return True
    if target.global_admin:
        return False
    return set(target.get_managed_domains()) <= set(actor.get_managed_domains())


@permissions_wrapper
def domain_admin(args, kwargs, model, key):
    """ The view is only available to specific domain admins.
    Global admins will still be able to access the resource.

    A model and key must be provided. The model will be queries
    based on the query parameter named after the key. The model may
    either be Domain or an Email subclass (or any class with a
    ``domain`` attribute which stores a related Domain instance).

    When the resource is a User, the manager must additionally outrank the
    target (see ``_can_manage_user``) so a domain manager cannot take over a
    higher-privileged account that owns a mailbox in the managed domain (#2685).
    Owner-managed aliases use the same rank check; orphaned owner aliases are
    restricted to global administrators.
    """
    obj = models.db.session.get(model, kwargs[key])
    if obj:
        actor = flask_login.current_user
        if actor.global_admin:
            return True
        domain = obj if type(obj) is models.Domain else obj.domain
        if domain not in actor.get_managed_domains():
            return False
        if isinstance(obj, models.User):
            return _can_manage_user(actor, obj)
        if isinstance(obj, models.Alias) and obj.owner_email:
            if obj.owner is None:
                return False
            return _can_manage_user(actor, obj.owner)
        return True


@permissions_wrapper
def owner(args, kwargs, model, key):
    """ The view is only available to the resource owner or manager.

    A model and key must be provided. The model will be queries
    based on the query parameter named after the key. The model may
    either be User or any model with a ``user`` attribute storing
    a user instance (like Fetch).

    If the query parameter is empty and the model is User, then
    the resource being accessed is supposed to be the current
    logged in user and access is obviously authorized.

    A manager accessing someone else's resource must outrank the target user
    (see ``_can_manage_user``), so a domain manager cannot e.g. mint an API
    token for a global admin who owns a mailbox in the managed domain (#2685).
    """
    if kwargs[key] is None and model == models.User:
        return True
    obj = models.db.session.get(model, kwargs[key])
    if obj:
        user = obj if type(obj) is models.User else obj.user
        if user.email == flask_login.current_user.email:
            return True
        return (
            user.domain in flask_login.current_user.get_managed_domains()
            and _can_manage_user(flask_login.current_user, user)
        )


@permissions_wrapper
def authenticated(args, kwargs):
    """ The view is only available to logged in users.
    """
    return True



def confirmation_required(action):
    """ View decorator that asks for a confirmation first.
    """
    def inner(function):
        @functools.wraps(function)
        def wrapper(*args, **kwargs):
            form = forms.ConfirmationForm()
            if form.validate_on_submit() and form.submit.data:
                return function(*args, **kwargs)
            action_text = action(*args, **kwargs) if callable(action) else action.format(*args, **kwargs)
            return flask.render_template(
                "confirm.html", action=action_text,
                form=form
            )
        return wrapper
    return inner
