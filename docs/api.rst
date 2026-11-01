API reference
=============

Client
------

.. autoclass:: pyentsoe.EntsoeClient
   :members:
   :show-inheritance:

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

Command line
------------

.. autofunction:: pyentsoe.main
