# Caps are the numbers in rules/caps.toml.
# Untrusted message_sent fires at 20 in 10 minutes. A trusted label uses 100.
# club_created fires at 3 in 1 day, invite_created at 10, link_created at 3.
# person_flagged fires at 10 distinct people in 1 day.
# A firing rule calls capture and opens a Coop job. It does not call the action service.

UserId: Entity[str] = EntityJson(type='User', path='$.user_id')
Behavior: str = JsonData(path='$.behavior')
Trusted: bool = HasLabel(entity=UserId, label='trusted')

MessageCount: int = VelocityCount(entity=UserId, behavior='message_sent', window=600)
ClubCount: int = VelocityCount(entity=UserId, behavior='club_created', window=86400)
InviteCount: int = VelocityCount(entity=UserId, behavior='invite_created', window=86400)
LinkCount: int = VelocityCount(entity=UserId, behavior='link_created', window=86400)
FlaggedPeople: int = DistinctCount(entity=UserId, behavior='person_flagged', window=86400)

UntrustedMessageVelocity = Rule(
    when_all=[
        Behavior == 'message_sent',
        not Trusted,
        MessageCount >= 20,
    ],
    description='Untrusted user sent 20 messages in 10 minutes',
)

TrustedMessageVelocity = Rule(
    when_all=[
        Behavior == 'message_sent',
        Trusted,
        MessageCount >= 100,
    ],
    description='Trusted user sent 100 messages in 10 minutes',
)

ClubVelocity = Rule(
    when_all=[
        Behavior == 'club_created',
        ClubCount >= 3,
    ],
    description='User created 3 clubs in 1 day',
)

InviteVelocity = Rule(
    when_all=[
        Behavior == 'invite_created',
        InviteCount >= 10,
    ],
    description='User created 10 invites in 1 day',
)

LinkVelocity = Rule(
    when_all=[
        Behavior == 'link_created',
        LinkCount >= 3,
    ],
    description='User created 3 links in 1 day',
)

PersonFlaggedVelocity = Rule(
    when_all=[
        Behavior == 'person_flagged',
        FlaggedPeople >= 10,
    ],
    description='User flagged 10 distinct people in 1 day',
)

WhenRules(
    rules_any=[
        UntrustedMessageVelocity,
        TrustedMessageVelocity,
        ClubVelocity,
        InviteVelocity,
        LinkVelocity,
        PersonFlaggedVelocity,
    ],
    then=[
        capture(entity=UserId),
        OpenCoopJob(entity=UserId, behavior=Behavior),
    ],
)
