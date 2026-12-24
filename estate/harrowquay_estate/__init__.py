"""The Harrowquay simulated retail estate: four systems of record for the lab.

Order management (oms), warehouse management (wms), procurement and transportation (tms)
share one SQLite database in the lab, each with its own tables and its own event source.
Every committed change writes a CloudEvents record to an outbox table in the same
transaction, which is what change capture reads from Chapter 7 onward.
"""

__version__ = "0.4.0"
