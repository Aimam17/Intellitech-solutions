"""Approved message templates. Agents fill them in; they never improvise the legal parts."""

from __future__ import annotations

OPT_OUT = ("\n\n—\nYou are receiving this because of your application or professional profile. Reply "
           "\"unsubscribe\" and we will not contact you again.")

TEMPLATES: dict[str, tuple[str, str]] = {
    "portal_access": ("Your application with {agency}",
                      "Hi {first_name},\n\nHere is your private link to see and manage your application for {role}, "
                      "approve or decline next steps, and control how your data is used:\n{link}\n\n"
                      "The link expires in {days} days.\n\n{sender}"),
    "signup_welcome": ("Your profile with {agency}",
                       "Hi {first_name},\n\nThanks for joining {agency}. Here is your private link to your profile, "
                       "where you can add or change your résumé, tell us what you are looking for, and control how your "
                       "data is used:\n{link}\n\nThe link expires in {days} days.\n\n{sender}"),
    "career_trial_reminder": ("Your free trial ends in {days_left} days",
                              "Hi {first_name},\n\nYour free trial of the career tools ends in {days_left} days. After "
                              "that, {after}. The plan costs ${price} a month and you can cancel any time with one "
                              "click here:\n{link}\n\nYour free account, applications and profile stay either way."
                              "\n\n{sender}"),
    "career_trial_ended": ("Your free trial has ended",
                           "Hi {first_name},\n\nYour free trial of the career tools has ended. {outcome}\nManage it "
                           "here:\n{link}\n\n{sender}"),
    "brief_review": ("Please check what we will share about you",
                     "Hi {first_name},\n\nBefore we share anything with the employer, please read the one-page brief we "
                     "wrote about you. Confirm it, or tell us what to correct:\n{link}\n\nNothing is shared until you "
                     "have confirmed it.\n\n{sender}"),
    "consent_request": ("Next step for {role}",
                        "Hi {first_name},\n\nThanks for your interest in {role}. Before we review your application, "
                        "please confirm how we may use your information and upload or confirm your résumé:\n{link}\n\n{sender}"),
    "assessment_invite": ("Technical exercise for {role}",
                          "Hi {first_name},\n\nThe next step for {role} is a short, standardized exercise that every "
                          "candidate for this role completes: \"{title}\" (about {minutes} minutes). Please submit it by "
                          "{due}.\n\nOpen it here: {link}\n\nIf you need an accommodation (extra time or another format), "
                          "use the same link to ask — it will not affect your application.\n\n{sender}"),
    "interview_slots": ("Interview times for {role}",
                        "Hi {first_name},\n\nPlease pick a time for your {kind} interview for {role} ({minutes} minutes):"
                        "\n{link}\n\nIf none of the times work, or you need an accommodation, tell us on the same page."
                        "\n\n{sender}"),
    "interview_confirmed": ("Interview confirmed: {role}",
                            "Hi {first_name},\n\nYour {kind} interview for {role} is confirmed for {when} ({tz}). A "
                            "calendar invitation follows.\n\n{sender}"),
    "submission_approval": ("May we present you to {employer}?",
                            "Hi {first_name},\n\nWe would like to present your application for {role} at {employer}. We "
                            "only do this with your approval. Please review the summary we would send and approve or "
                            "decline here:\n{link}\n\n{sender}"),
    "employer_new_candidate": ("Candidate for {role}: review in your portal",
                               "Hi {contact_name},\n\n{agency} has presented a candidate for {role}. Review the profile, "
                               "evidence summary and record your decision here:\n{link}\n\n{sender}"),
    "status_update": ("Update on {role}", "Hi {first_name},\n\n{text}\n\n{sender}"),
    "interview_rescheduled": ("New interview times for {role}",
                              "Hi {first_name},\n\nAs requested, your {kind} interview for {role} has been released. "
                              "Please pick a new time here:\n{link}\n\n{sender}"),
    "offer_received": ("Offer from {employer} for {role}",
                       "Hi {first_name},\n\n{employer} would like to offer you the role {role}: base salary {salary}, "
                       "start date {start}. Please review and accept or decline in your portal:\n{link}\n\n"
                       "Take the time you need; you can ask us anything about the offer before you decide.\n\n{sender}"),
    "retention_checkin": ("How is the new role going?",
                          "Hi {first_name},\n\nIt has been about {days} days since you started as {role}. We would "
                          "like to hear how it is going: a one-minute rating in your portal helps us look after you "
                          "and the people we place after you.\n{link}\n\n{sender}"),
    "employer_checkin": ("Check-in: {role}",
                         "Hi {contact_name},\n\nIt has been about {days} days since your new {role} started. Please "
                         "rate the placement and tell us anything we should know:\n{link}\n\n{sender}"),
    "outreach_follow_up": ("Re: {role}",
                           "Hi {first_name},\n\nFollowing up on my note about {role}. If the timing isn't right, no "
                           "problem — just let me know and I won't follow up again.\n\n{sender}"),
}

# Messages that are transactional for an engaged candidate (may auto-send when policy allows).
TRANSACTIONAL = {"portal_access", "signup_welcome", "career_trial_reminder", "career_trial_ended",
                 "consent_request", "brief_review", "assessment_invite", "interview_slots", "interview_confirmed",
                 "submission_approval", "status_update", "interview_rescheduled", "offer_received", "retention_checkin",
                 "employer_checkin"}


class _Default(dict):
    def __missing__(self, key):
        return ""


def render(name: str, **values) -> tuple[str, str]:
    subject, body = TEMPLATES[name]
    values = _Default({k: ("" if v is None else v) for k, v in values.items()})
    return subject.format_map(values), body.format_map(values)
