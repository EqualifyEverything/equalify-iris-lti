"""Who counts as course staff in a launch.

Equalify Iris is for the people who manage a course: they read the Iris
disclaimer, connect the tool to Canvas, review what Iris made and publish it.
Students get published accessible versions in Files and in course content,
and never need the tool itself. Canvas tells the two apart with the LTI roles
claim, which carries roles in this course ("membership"), roles anywhere in
the institution and system roles.

Course staff are those with a staff role in this course. A Canvas
administrator counts too, but only where they have no role of their own in
the course: an administrator of some sub-account who is enrolled here as a
student is a student here. Institution-level "Instructor" never counts: it
means "teaches somewhere", not "teaches this course". (A faculty member
taking a training course as a student arrives with it.)
"""

from __future__ import annotations

MEMBERSHIP = "http://purl.imsglobal.org/vocab/lis/v2/membership"

TEACHER_ROLES = frozenset(
    {
        f"{MEMBERSHIP}#Instructor",
        f"{MEMBERSHIP}/Instructor#TeachingAssistant",
    }
)

COURSE_STAFF_ROLES = TEACHER_ROLES | frozenset(
    {
        f"{MEMBERSHIP}#ContentDeveloper",
        f"{MEMBERSHIP}#Administrator",
    }
)

ADMIN_ROLES = frozenset(
    {
        "http://purl.imsglobal.org/vocab/lis/v2/institution/person#Administrator",
        "http://purl.imsglobal.org/vocab/lis/v2/system/person#Administrator",
        "http://purl.imsglobal.org/vocab/lis/v2/system/person#SysAdmin",
    }
)


def _roles(roles: list[str] | None) -> list[str]:
    return [str(role) for role in roles or []]


def has_course_role(roles: list[str] | None) -> bool:
    """True when the launch carries any role in this course."""
    return any(role.startswith(MEMBERSHIP) for role in _roles(roles))


def is_staff(roles: list[str] | None) -> bool:
    """True when the launch carries a staff role in this course, or is a
    Canvas administrator with no role of their own in it."""
    found = _roles(roles)
    if any(role in COURSE_STAFF_ROLES for role in found):
        return True
    return not has_course_role(found) and any(role in ADMIN_ROLES for role in found)


def is_teacher(roles: list[str] | None) -> bool:
    """An instructor or TA of this course: who may own it for the watcher."""
    return any(role in TEACHER_ROLES for role in _roles(roles))
