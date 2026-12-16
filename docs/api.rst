.. _mailu_restful_api:

Mailu RESTful API
=================

Mailu offers a RESTful API for changing the Mailu configuration.
Anything that can be configured via the Mailu web administration interface,
can also be configured via the API.

The Mailu API can be configured via the setup utility (setup.mailu.io).
It can also be manually configured via mailu.env:

* ``API`` - Expose the API interface (value: true, false)
* ``API_TOKEN`` - API token for authentication (with minimum length of 3 characters)

The API interface is available at ``/api``.

For more information refer to the detailed descriptions in the
:ref:`configuration reference <advanced_settings>`.


Swagger.json
------------

The swagger.json file can be retrieved via: https://myserver/api/v1/swagger.json

The swagger.json file can be consumed in programs such as Postman for generating all API calls.

Passkey policy and account setup
--------------------------------

The versioned API exposes ``passkey_require_enrollment`` on domain create,
read, and update operations. User create, read, and update operations expose
``passkey_enroll_next_login``. These fields use the same policy as the
corresponding domain and user administration forms. ``raw_password`` is
optional when creating a user, so an account can be created for setup through
a one-time link without first assigning a password.

To generate or replace a one-time account setup or recovery link, send an
authenticated ``POST`` request to ``/api/v1/user/{email}/setup-link``. The
response contains the URL and its UTC expiration time. Generating a replacement
invalidates any previous link for that user. The link can set a password or add
a passkey according to the account's policy and the configured
``ACCOUNT_SETUP_TOKEN_TTL``.


.. _scim_provisioning:

SCIM provisioning
-----------------

An identity provider such as authentik or Keycloak can create, update, disable
and delete mailboxes, and keep aliases in step with its groups, through SCIM 2.0 (RFC 7643 and RFC 7644). The endpoints
are at ``/api/scim/v2`` and need ``API=true``:

* ``SCIM_TOKEN`` - bearer token for the SCIM endpoints. SCIM is off while it is
  empty. It is separate from ``API_TOKEN``, which SCIM does not accept.
* ``SCIM_DOMAINS`` - comma-separated domains whose mailboxes and aliases SCIM
  may see and change, or ``*`` for all. While it is empty, SCIM sees nothing.

``/Users`` are mailboxes:

* ``userName`` is the mailbox address. It cannot change, and must not belong
  to an existing mailbox or alias when a user is created.
* ``displayName`` (or ``name``) sets the displayed name, ``active`` enables or
  disables the mailbox, and ``externalId`` is stored for the provider.
* A password can be set when a user is created, but not changed through SCIM.
* Deleting a user disables the mailbox and keeps its messages. The address
  stays taken, and the user's SCIM id stops working.
* Disabling or deleting a user ends their web sessions and makes their OAuth2
  mail apps sign in again.

Existing mailboxes in ``SCIM_DOMAINS`` are visible to SCIM too, so a provider
can link its users to them. When it tries to create a user whose mailbox
already exists, it gets a ``409`` and can then look the mailbox up with
``filter=userName eq "address"``. Mailbox SCIM ids are not part of
``config-export``, so after an import the provider links its users again the
same way.

``/Groups`` are aliases created through SCIM:

* The alias address is ``aliasAddress`` in the extension
  ``urn:ietf:params:scim:schemas:extension:mailu:2.0:Group``, which a group
  must have. It cannot change, and must not belong to an existing mailbox or
  alias when the group is created.
* ``displayName`` is stored as the alias comment.
* ``members`` are SCIM users, and the alias delivers to their mailboxes.
  Other destinations added to the alias in Mailu are kept when the members
  change.
* Deleting a group deletes the alias. Deleting a user removes it from groups.
* Aliases not created through SCIM are not groups, and SCIM cannot see them.

An authentik group mapping only needs to add the extension, for example from a
``mailu_alias`` group attribute:

.. code-block:: python

   alias = group.attributes.get("mailu_alias")
   if not alias:
       raise SkipObject
   return {
       "schemas": [
           "urn:ietf:params:scim:schemas:core:2.0:Group",
           "urn:ietf:params:scim:schemas:extension:mailu:2.0:Group",
       ],
       "displayName": group.name,
       "urn:ietf:params:scim:schemas:extension:mailu:2.0:Group": {"aliasAddress": alias},
   }

Lists support the ``startIndex`` and ``count`` parameters and one filter:
``userName eq`` or ``externalId eq`` for users, ``displayName eq`` or
``externalId eq`` for groups. Bulk operations, sorting and ETags are not
supported, as ``/ServiceProviderConfig`` reports.


In-built SwaggerUI
------------------
The Mailu API comes with an in-built SwaggerUI. It is a web client that allows
anyone to visualize and interact with the Mailu API.

The API is accessible via the URL: https://myserver/api/
