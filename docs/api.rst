API reference
=============

Client
------

.. autoclass:: pyentsoe.EntsoeClient
   :members:
   :show-inheritance:
   :exclude-members: distribution, project_url, default_base_url,
      default_timeout, rate_limit, default_rate, throttle_key, retry_policy,
      logger, error_class, key_env, key_params, key_header, key_required,
      missing_key_message, response_encoding, default_cache_ttl,
      force_user_agent, announce_each_attempt, default_connect_timeout,
      session_user_agent, live_retry_policy

Request limit
-------------

.. data:: pyentsoe.RATE_LIMIT

   The API's limit, 400 requests a minute per token (a ``wrapkit.http.RateLimit``).
   Every :class:`~pyentsoe.EntsoeClient` waits on a throttle built from it.

Bidding zones
-------------

.. data:: pyentsoe.AREAS

   Bidding-zone names (following ``entsoe-py``, e.g. ``"DE_LU"``, ``"IT_NORD"``)
   mapped to their :class:`~pyentsoe.Area`.

.. autoclass:: pyentsoe.Area
   :no-members:

.. autofunction:: pyentsoe.lookup

Parsing
-------

.. autofunction:: pyentsoe.parse_prices

Errors
------

.. autoexception:: pyentsoe.EntsoeError
   :show-inheritance:

.. autoexception:: pyentsoe.EntsoeAuthError
   :show-inheritance:

.. autoexception:: pyentsoe.EntsoeHTTPError
   :show-inheritance:

.. autoexception:: pyentsoe.NoMatchingDataError
   :show-inheritance:

.. autoexception:: pyentsoe.EntsoeRateLimitError
   :show-inheritance:

.. autoexception:: pyentsoe.RateLimitError
   :show-inheritance:

Command line
------------

.. autofunction:: pyentsoe.main
