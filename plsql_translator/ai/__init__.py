"""BYO-key AI document generation.

Nothing in this package opens a network connection. Only a provider adapter may, and only when
generation_service.submit calls it after the user's consent. The only provider in step 4 is the
offline FakeProvider.
"""
