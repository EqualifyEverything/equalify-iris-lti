"""The campuses one deployment serves.

A campus is one institution's Canvas: its LTI keys, its Canvas API key, the
Iris it converts with, and its data, which no other campus can reach.

The home campus is the one ``.env`` describes (``LTI_*``, ``CANVAS_*``), and
its data stays where it always was. With ``MULTI_CAMPUS`` on, other campuses
join by an invite link and Canvas's Dynamic Registration
(``connector.lti.registration``) and convert with the home campus's Iris
unless they are given one of their own.
"""
