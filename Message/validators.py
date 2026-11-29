from django.utils.translation import gettext_lazy as _

from smartdjango import Error, Code


@Error.register
class MessageErrors:
    ANONYMOUS_GROUP_TEXT_ONLY = Error(message=_('Group anonymity supports text, stickers, photos, locations and files'), code=Code.Forbidden)
    NOT_A_MEMBER = Error(message=_('You are not a member of this chat'), code=Code.Forbidden)
    NOT_EXISTS = Error(message=_('Message does not exist'), code=Code.NotFound)
    NOT_OWNER = Error(message=_('You are not the owner of this message'), code=Code.Forbidden)
    RECALL_WINDOW_EXPIRED = Error(message=_('The message recall window has expired'), code=Code.Forbidden)
    MESSAGE_LOCKED = Error(message=_('Locked messages cannot be recalled'), code=Code.Forbidden)
    CHAT_MUTED = Error(message=_('You are currently muted from sending chat messages'), code=Code.Forbidden)
    TYPE_INVALID = Error(message=_('Invalid message type'), code=Code.BadRequest)
    CONTENT_EMPTY = Error(message=_('Message content cannot be empty'), code=Code.BadRequest)
    CONTENT_TOO_LONG = Error(message=_('Message content is too long'), code=Code.BadRequest)
    PAYLOAD_INVALID = Error(message=_('Invalid message payload'), code=Code.BadRequest)
    MEDIA_KIND_INVALID = Error(message=_('Invalid media kind'), code=Code.BadRequest)
    AUDIO_DURATION_INVALID = Error(message=_('Audio message cannot exceed 60 seconds'), code=Code.BadRequest)
    AUDIO_FILE_INVALID = Error(message=_('The audio recording is empty or invalid'), code=Code.BadRequest)
    REPLY_TARGET_INVALID = Error(message=_('The replied message is not in this chat'), code=Code.BadRequest)
    REPLY_TEXT_ONLY = Error(message=_('Only text messages can reply to another message'), code=Code.BadRequest)
    PIN_FORBIDDEN = Error(message=_('You cannot manage locked messages in this chat'), code=Code.Forbidden)
    PIN_LIMIT_REACHED = Error(message=_('This chat allows up to {limit} locked messages'), code=Code.BadRequest)
    PIN_MEMBER_LIMIT_REACHED = Error(message=_('You can lock up to 3 messages in this group'), code=Code.BadRequest)
    PIN_OWNER_LIMIT_REACHED = Error(message=_('Group owners can lock up to {limit} messages in this group'), code=Code.BadRequest)
    MAP_ACCESS_DIRECT_ONLY = Error(message=_('Map access can only be shared in a direct chat'), code=Code.BadRequest)
    MAP_ACCESS_TARGET_INVALID = Error(message=_('The map access recipient is invalid'), code=Code.BadRequest)
    SYSTEM_MESSAGE_FORBIDDEN = Error(message=_('System messages cannot be managed by users'), code=Code.Forbidden)
    HISTORY_RECOVERY_VERIFICATION_REQUIRED = Error(message=_('Verify your account before restoring chat history'), code=Code.Forbidden)
    HISTORY_RECOVERY_LIMIT_REACHED = Error(message=_('Chat history recovery limit reached'), code=Code.Forbidden)
    HISTORY_RECOVERY_EMPTY = Error(message=_('There are no hidden messages to restore'), code=Code.BadRequest)
    FORWARD_UNSUPPORTED = Error(message=_('This message cannot be forwarded'), code=Code.BadRequest)
    FORWARD_AUDIO_BUNDLE_ONLY = Error(message=_('Voice messages can only be forwarded as a chat history card'), code=Code.BadRequest)
    FORWARD_TARGET_INVALID = Error(message=_('Invalid forwarding target'), code=Code.BadRequest)
    MEDIA_ASSET_INVALID = Error(message=_('The cloud resource is unavailable'), code=Code.BadRequest)
    MEDIA_STORAGE_EXCEEDED = Error(message=_('Cloud storage is full'), code=Code.BadRequest)
    MEDIA_ASSET_IN_USE = Error(message=_('This resource is still used by messages'), code=Code.BadRequest)


class MessageValidator:
    MAX_CONTENT_LENGTH = 512
    MAX_AUDIO_DURATION_SECONDS = 60
    MAX_CLIENT_MESSAGE_ID_LENGTH = 64
