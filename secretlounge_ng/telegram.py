import telebot
import logging
import time
import json
import re
import threading
from typing import Optional
from functools import partial

from . import core
from . import replies as rp
from .util import MutablePriorityQueue, ScoreKeeper, genTripcode, chooseRandom
from .globals import *
from .core import load_printers, load_karma

# module constants
MEDIA_FILTER_TYPES = ("photo", "animation", "document", "video", "video_note", "sticker")
CAPTIONABLE_TYPES = ("photo", "audio", "animation", "document", "video", "voice")
COPYABLE_TYPES = ("story", "location", "venue", "contact", "video_note")
SPOILERABLE_TYPES = ("photo", "video", "animation")
HIDE_FORWARD_FROM = set(s.lower() for s in [
	"anonymize_bot", "anonfacebot", "anonymousforwarderbot", "anonomiserbot",
	"anonymous_forwarder_nashenasbot", "anonymous_forward_bot", "mirroring_bot",
	"anonymizbot", "forwardscoverbot", "anonymousmcjnbot", "mirroringbot",
	"anonymousforwarder_bot", "anonymousforwardbot", "anonymous_forwarder_bot",
	"anonymousforwardsbot", "hiddenlybot", "forwardcoveredbot", "anonym2bot",
	"antiforwardedbot", "noforward_bot", "anonymous_telegram_bot",
	"forwards_cover_bot", "forwardshidebot", "forwardscoversbot",
	"noforwardssourcebot", "antiforwarded_v2_bot", "forwardcoverzbot",
	"captionremove_bot", "caption_remove_bot", "nocaption_bot",
	"captionsremovebot", "captionremover_bot", "forwardcoversrobot",
	"v2forwardscoverbot", "album_collector_bot", "forwards_cover_kr_bot",
])

assert len(set(CAPTIONABLE_TYPES).intersection(COPYABLE_TYPES)) == 0

TMessage = telebot.types.Message

# module variables

bot: telebot.TeleBot = None
db = None
ch = None
message_queue = MutablePriorityQueue()
reply_ratelimiter = ScoreKeeper(MAX_REPLIES_PER_MINUTE, 0)
# dict((chat_id, media_group_id) -> {"items": [ev, ...], "deadline": float})
# `media_group_id` is a string and unique per chat, never cast it to int
pending_albums = {}
pending_albums_lock = threading.Lock()
registered_commands = {}
printer_cmds = None
karma_cmds = None

# settings
linked_network: Optional[dict] = None

def init(config: dict, _db, _ch):
	global bot, db, ch, message_queue, linked_network, enable_tripcode_toggle, enable_media_albums, printer_cmds, karma_cmds, allow_downvotes, enable_stickers_min_karma, stickers_min_karma, enable_sensitive_media_min_karma, sensitive_media_min_karma, self_karma

	if not config.get("bot_token") or ":" not in config["bot_token"]:
		logging.error("No Telegram bot token specified")
		exit(1)

	logging.getLogger("urllib3").setLevel(logging.WARNING) # very noisy with debug otherwise
	telebot.apihelper.READ_TIMEOUT = 20

	bot = telebot.TeleBot(config["bot_token"], threaded=False)
	db = _db
	ch = _ch

	allow_contacts = config["allow_contacts"]
	allow_documents = config["allow_documents"]

	allow_downvotes = config.get("allow_downvotes", False)

	linked_network = config.get("linked_network")
	if linked_network is not None and not isinstance(linked_network, dict):
		logging.error("Wrong type for 'linked_network'")
		exit(1)
	message_reaction_upvote = config.get("message_reaction_upvote", True)
	enable_tripcode_toggle = config.get("enable_tripcode_toggle", False)
	enable_media_albums = config.get("enable_media_albums", False)
	enable_stickers_min_karma = config.get("enable_stickers_min_karma", False)
	stickers_min_karma = config.get("stickers_min_karma", 0)
	enable_sensitive_media_min_karma = config.get("enable_sensitive_media_min_karma", False)
	sensitive_media_min_karma = config.get("sensitive_media_min_karma", 0)
	self_karma = config.get("self_karma", None)
	if "printers_path" in config.keys():
		printer_cmds = load_printers(config["printers_path"])
	else:
		logging.warning(f"printers_path not found in config.yml")
	if "karma_path" in config.keys():
		karma_cmds = load_karma(config["karma_path"])
	else:
		logging.warning(f"karma_path not found in config.yml")

	types = [
		"text", "location", "venue", "story", "animation", "audio", "photo",
		"sticker", "video", "video_note", "voice", "poll"
	]
	if allow_contacts:
		types += ["contact"]
	if allow_documents:
		types += ["document"]

	cmds = [
		"start", "stop", "users", "info", "motd", "toggledebug", "togglekarma",
		"version", "source", "modhelp", "adminhelp", "modsay", "adminsay", "mod",
		"admin", "warn", "delete", "remove", "uncooldown", "blacklist", "s", "sign",
		"tripcode", "t", "tsign", "cleanup", "privacy", "toggletripcode", "togglesfw", "pin"
	]
	for c in cmds: # maps /<c> to the function cmd_<c>
		c = c.lower()
		registered_commands[c] = globals()["cmd_" + c]

	def wrap(func, *args, **kwargs):
		try:
			func(*args, **kwargs)
		except Exception as e:
			logging.error("Exception raised in event handler: %s", e)

	bot.message_handler(
		content_types=types, chat_types=["private"]
	)(partial(wrap, relay))
	if message_reaction_upvote:
		bot.message_reaction_handler()(partial(wrap, message_reaction))

def run():
	assert not bot.threaded
	while True:
		try:
			bot.polling(
				non_stop=True, long_polling_timeout=49,
				allowed_updates=["message", "message_reaction"]
			)
		except Exception as e:
			# you're not supposed to call .polling() more than once but I'm left with no choice
			logging.warning("%s while polling Telegram, retrying.", type(e).__name__)
			time.sleep(1)

def register_tasks(sched):
	# reply rate-limit resets fully every minute
	sched.register((lambda: reply_ratelimiter.decrease(9999)), minutes=1)
	# cache expiration
	def task():
		ids = ch.expire()
		if len(ids) == 0:
			return
		n = 0
		def f(item):
			nonlocal n
			if item.msid in ids:
				n += 1
				return True
			return False
		message_queue.delete(f)
		if n > 0:
			logging.warning("Failed to deliver %d messages before they expired from cache.", n)
	sched.register(task, hours=6) # (1/4) * cache duration
	# relay buffered media albums once their deadline passes
	sched.register(flush_pending_albums, seconds=1)

# Wraps a telegram user in a consistent class
class UserContainer(core.IUserContainer):
	def __init__(self, u: telebot.types.User):
		self.id = u.id
		self.username = u.username
		self.realname = u.first_name
		if u.last_name is not None:
			self.realname += " " + u.last_name

def split_command(text: str):
	if " " not in text:
		return text[1:].lower(), ""
	pos = text.find(" ")
	return text[1:pos].lower(), text[pos+1:].strip()

def takesArgument(optional=False):
	def f(func):
		def wrap(ev: TMessage):
			_, arg = split_command(ev.text)
			if arg == "" and not optional:
				return
			return func(ev, arg)
		return wrap
	return f

def wrap_core(func, reply_to=False):
	def f(ev):
		m = func(UserContainer(ev.from_user))
		send_answer(ev, m, reply_to=reply_to)
	return f

def send_answer(ev: TMessage, m, reply_to=False):
	if m is None:
		return
	elif isinstance(m, list):
		for m2 in m:
			send_answer(ev, m2, reply_to)
		return

	if not reply_ratelimiter.increase(ev.chat.id, 1):
		logging.debug("Dropping reply due to rate limit: %r", m)
		return

	reply_to = ev.message_id if reply_to else None
	def f(ev=ev, m=m):
		while True:
			try:
				send_to_single_inner(ev.chat.id, m, reply_to=reply_to)
			except telebot.apihelper.ApiException as e:
				retry = check_telegram_exc(e, None)
				if retry:
					continue
				return
			break

	try:
		user = db.getUser(id=ev.from_user.id)
	except KeyError as e:
		user = None # happens on e.g. /start
	put_into_queue(user, None, f)

# TODO: find a better place for this
def allow_message_text(text):
	if text is None or text == "":
		return True
	# Mathematical Alphanumeric Symbols: has convincing looking bold text
	if any(0x1D400 <= ord(c) <= 0x1D7FF for c in text):
		return False
	return True

# determine spam score for message `ev`
def calc_spam_score(ev: TMessage):
	if not allow_message_text(ev.text) or not allow_message_text(ev.caption):
		return 999

	s = SCORE_BASE_MESSAGE
	if is_forward(ev):
		s = SCORE_BASE_FORWARD

	if ev.content_type == "sticker":
		return SCORE_STICKER
	elif ev.content_type == "text":
		pass
	else:
		return s
	s += len(ev.text) * SCORE_TEXT_CHARACTER + ev.text.count("\n") * SCORE_TEXT_LINEBREAK
	return s

###

# Formatting for user messages, which are largely passed through as-is

class FormattedMessage():
	html: bool
	content: str
	def __init__(self, html, content):
		self.html = html
		self.content = content

class FormattedMessageBuilder():
	text_content: str
	# initialize builder with first argument that isn't None
	def __init__(self, *args):
		self.text_content = next(filter(lambda x: x is not None, args))
		self.inserts = {}
	def get_text(self):
		return self.text_content

	# insert `content` at `pos`, `html` indicates HTML or plaintext
	# if `pre` is set content will be inserted *before* existing insertions
	def insert(self, pos, content, html=False, pre=False):
		def cat(a, b):
			return (b + a) if pre else (a + b)
		i = self.inserts.get(pos)
		if i is not None:
			# only turn insert into HTML if strictly necessary
			if i[0] == html:
				i = ( i[0], cat(i[1], content) )
			elif not i[0]:
				i = ( True, cat(escape_html(i[1]), content) )
			else: # not html
				i = ( True, cat(i[1], escape_html(content)) )
		else:
			i = (html, content)
		self.inserts[pos] = i
	def prepend(self, content: str, html=False):
		self.insert(0, content, html, True)
	def append(self, content: str, html=False):
		self.insert(len(self.text_content), content, html)
	def enclose(self, pos1: int, pos2: int, content_begin: str, content_end: str, html=False):
		self.insert(pos1, content_begin, html)
		self.insert(pos2, content_end, html, True)

	# build message, will consume all inserts
	def build(self, force=False) -> Optional[FormattedMessage]:
		if len(self.inserts) == 0:
			if force:
				return FormattedMessage(False, self.text_content)
			return None
		html = any(i[0] for i in self.inserts.values())
		norm = lambda i: i[1] if i[0] == html else escape_html(i[1])
		s = ""
		for idx, c in enumerate(self.text_content):
			i = self.inserts.pop(idx, None)
			if i is not None:
				s += norm(i)
			s += escape_html(c) if html else c
		i = self.inserts.pop(len(self.text_content), None)
		if i is not None:
			s += norm(i)
		assert len(self.inserts) == 0
		return FormattedMessage(html, s)

# Append inline URLs from the message `ev` to `fmt` so they are preserved even
# if the original formatting is stripped
def formatter_replace_links(ev: TMessage, fmt: FormattedMessageBuilder):
	entities = ev.caption_entities or ev.entities
	if entities is None:
		return
	for ent in entities:
		if ent.type == "text_link":
			if ent.url.startswith("tg://"):
				continue # doubt anyone needs these
			if "://t.me/" in ent.url and "?start=" in ent.url:
				continue # deep links look ugly and are likely not important
			fmt.append("\n(%s)" % ent.url)

# Add inline links for >>>/name/ syntax depending on configuration
def formatter_network_links(fmt: FormattedMessageBuilder):
	if not linked_network:
		return
	for m in re.finditer(r'>>>/([a-zA-Z0-9]+)/', fmt.get_text()):
		link = linked_network.get(m.group(1).lower())
		if link:
			# we use a tg:// URL here because it avoids web page preview
			fmt.enclose(m.start(), m.end(),
				"<a href=\"tg://resolve?domain=%s\">" % link, "</a>", True)

# Add signed message formatting for User `user` to `fmt`
def formatter_signed_message(user: core.User, fmt: FormattedMessageBuilder):
	fmt.append(" <a href=\"tg://user?id=%d\">" % user.id, True)
	fmt.append("~~" + user.getFormattedName())
	fmt.append("</a>", True)

# Add tripcode message formatting for User `user` to `fmt`
def formatter_tripcoded_message(user: core.User, fmt: FormattedMessageBuilder):
	tripname, tripcode = genTripcode(user.tripcode)
	# due to how prepend() works the string is built right-to-left
	fmt.prepend("</code>:\n", True)
	fmt.prepend(tripcode)
	fmt.prepend("</b> <code>", True)
	fmt.prepend(tripname)
	fmt.prepend("<b>", True)

###

# Message sending (queue-related)

class QueueItem():
	__slots__ = ("user_id", "msid", "func")
	def __init__(self, user, msid, func):
		self.user_id = None # who this item is being delivered to
		if user is not None:
			self.user_id = user.id
		self.msid = msid # message id connected to this item
		self.func = func
	def call(self):
		try:
			self.func()
		except Exception as e:
			logging.error("Exception raised during queued message: %s", e)

def get_priority_for(user):
	if user is None:
		# user doesn't exist (yet): handle as rank=0, lastActive=<now>
		# cf. User.getMessagePriority in database.py
		return max(RANKS.values()) << 16
	return user.getMessagePriority()

def put_into_queue(user, msid, f):
	message_queue.put(get_priority_for(user), QueueItem(user, msid, f))

def send_thread():
	while True:
		item = message_queue.get()
		item.call()

###

# Message sending (functions)

def is_forward(ev: TMessage):
	return ev.forward_origin is not None

def should_hide_forward(ev: TMessage):
	# Hide forwards from anonymizing bots that have recently become popular.
	# The main reason is that the bot API heavily penalizes forwarding and the
	# 'Forwarded from Anonymize Bot' provides no additional/useful information.
	if isinstance(ev.forward_origin, telebot.types.MessageOriginUser):
		return (ev.forward_origin.sender_user.username or "").lower() in HIDE_FORWARD_FROM
	return False

def reply_parameters(message_id: int) -> telebot.types.ReplyParameters:
	return telebot.types.ReplyParameters(message_id, allow_sending_without_reply=True)

def resend_message(chat_id, ev: TMessage, reply_to=None, force_caption: Optional[FormattedMessage]=None, spoiler_media=False):
	if should_hide_forward(ev):
		pass
	elif is_forward(ev):
		# forward message instead of re-sending the contents
		return bot.forward_message(chat_id, ev.chat.id, ev.message_id)

	kwargs = {}
	if reply_to is not None:
		kwargs["reply_parameters"] = reply_parameters(reply_to)
	# relay media as spoiler if the sender marked it as such
	if ev.content_type in SPOILERABLE_TYPES and ev.has_media_spoiler:
		kwargs["has_spoiler"] = True
	# spoiler all media for recipients who turned on SFW mode
	if spoiler_media and ev.content_type in SPOILERABLE_TYPES:
		kwargs["has_spoiler"] = True
	if ev.content_type in CAPTIONABLE_TYPES:
		if force_caption is not None:
			kwargs["caption"] = force_caption.content
			if force_caption.html:
				kwargs["parse_mode"] = "HTML"
		else:
			kwargs["caption"] = ev.caption
		if ev.show_caption_above_media:
			kwargs["show_caption_above_media"] = True

	# re-send message based on content type
	if ev.content_type == "text":
		return bot.send_message(chat_id, ev.text, **kwargs)
	elif ev.content_type == "photo":
		photo = sorted(ev.photo, key=lambda e: e.width*e.height, reverse=True)[0]
		return bot.send_photo(chat_id, photo.file_id, **kwargs)
	elif ev.content_type == "audio":
		for prop in ("performer", "title"):
			kwargs[prop] = getattr(ev.audio, prop)
		return bot.send_audio(chat_id, ev.audio.file_id, **kwargs)
	elif ev.content_type == "animation":
		return bot.send_animation(chat_id, ev.animation.file_id, **kwargs)
	elif ev.content_type == "document":
		return bot.send_document(chat_id, ev.document.file_id, **kwargs)
	elif ev.content_type == "video":
		return bot.send_video(chat_id, ev.video.file_id, **kwargs)
	elif ev.content_type == "voice":
		return bot.send_voice(chat_id, ev.voice.file_id, **kwargs)
	elif ev.content_type in COPYABLE_TYPES:
		return bot.copy_message(chat_id, ev.chat.id, ev.message_id)
	elif ev.content_type == "sticker":
		return bot.send_sticker(chat_id, ev.sticker.file_id, **kwargs)
	elif ev.content_type == "poll":
		# we generally shouldn't get here, but if we do ignore silently
		return
	else:
		raise NotImplementedError("content_type = %s" % ev.content_type)

# send a message `ev` (multiple types possible) to Telegram ID `chat_id`
# returns the sent Telegram message
def send_to_single_inner(chat_id, ev, reply_to=None, force_caption=None, spoiler_media=False):
	if isinstance(ev, rp.Reply):
		kwargs2 = {}
		if reply_to is not None:
			kwargs2["reply_parameters"] = reply_parameters(reply_to)
		if ev.type == rp.types.CUSTOM:
			kwargs2["link_preview_options"] = telebot.types.LinkPreviewOptions(is_disabled=True)
		elif ev.type == rp.types.KARMA_NOTIFICATION or ev.type == rp.types.KARMA_THANK_YOU:
			kwargs2["message_effect_id"] = rp.parseEmoji(DEFAULT_KARMA_EFFECT)
		elif ev.type == rp.types.KARMA_CUSTOM:
			kwargs2["message_effect_id"] = rp.parseEmoji(ev.kwargs.get("effect", DEFAULT_KARMA_EFFECT))
		kwargs2["parse_mode"] = "HTML"
		return bot.send_message(chat_id, rp.formatForTelegram(ev), **kwargs2)
	elif isinstance(ev, FormattedMessage):
		kwargs2 = {}
		if reply_to is not None:
			kwargs2["reply_parameters"] = reply_parameters(reply_to)
		if ev.html:
			kwargs2["parse_mode"] = "HTML"
		return bot.send_message(chat_id, ev.content, **kwargs2)

	return resend_message(chat_id, ev, reply_to=reply_to, force_caption=force_caption, spoiler_media=spoiler_media)

# queue sending of a single message `ev` (multiple types possible) to User `user`
# this includes saving of the sent message id to the cache mapping.
# `reply_msid` can be a msid of the message that will be replied to
# `force_caption` can be a FormattedMessage to set the caption for resent media
def send_to_single(ev, msid, user, *, reply_msid=None, force_caption=None):
	# set reply_to_message_id if applicable
	reply_to = None
	if reply_msid is not None:
		reply_to = ch.getMapping(user.id, reply_msid)

	# resolve the recipient's SFW setting before queueing,
	# since the send thread processes items later
	spoiler_media = user.toggleSfw

	user_id = user.id
	def f():
		while True:
			try:
				ev2 = send_to_single_inner(user_id, ev, reply_to, force_caption, spoiler_media)
			except telebot.apihelper.ApiException as e:
				retry = check_telegram_exc(e, user_id)
				if retry:
					continue
				return
			break
		ch.saveMapping(user_id, msid, ev2.message_id)
	put_into_queue(user, msid, f)

# queue sending of a media album `media` (list of InputMedia) to User `user`
# for forwarded albums pass `forward=(from_chat, message_ids)` instead of `media`,
# which forwards the original messages, keeping the "Forwarded from" attribution
# `msids` are the cache message ids, one per album item
# mirrors send_to_single but sends a native album via send_media_group/forward_messages; keep in sync
def send_album_to_single(user, msids, media=None, forward=None):
	user_id = user.id
	def f():
		while True:
			u = db.getUser(id=user_id)
			if not u.isJoined():
				return # user left while the album was queued or sending (/stop race)
			try:
				if forward is not None:
					messages = bot.forward_messages(user_id, forward[0], forward[1])
				else:
					messages = bot.send_media_group(user_id, media)
			except telebot.apihelper.ApiException as e:
				retry = check_telegram_exc(e, user_id)
				if retry:
					continue
				return
			break
		for msid, msg in zip(msids, messages):
			ch.saveMapping(user_id, msid, msg.message_id)
	# the whole album is one queue item, keyed by the first msid
	put_into_queue(user, msids[0], f)

# delete message with `id` in Telegram chat `user_id`
def delete_message_inner(user_id, id):
	while True:
		try:
			bot.delete_message(user_id, id)
		except telebot.apihelper.ApiException as e:
			retry = check_telegram_exc(e, None)
			if retry:
				continue
			return
		break

# pin message with `id` in Telegram chat `user_id`
# mirrors the pattern of delete_message_inner for rate limit handling
def pin_message_inner(user_id, id):
	while True:
		try:
			bot.pin_chat_message(user_id, id)
		except telebot.apihelper.ApiException as e:
			retry = check_telegram_exc(e, user_id)
			if retry:
				continue
			return
		break

# look at given exception to force-leave the user if bot was blocked
# returns True if message sending should be retried
def check_telegram_exc(e: telebot.apihelper.ApiException, user_id):
	errmsgs = ("bot was blocked by the user", "user is deactivated",
		"bot can't initiate conversation", "have no write access to the chat")
	if any(msg in e.result.text for msg in errmsgs):
		if user_id is not None:
			core.force_user_leave(user_id)
		return False

	if "Bad Gateway" in e.result.text or "Gateway Timeout" in e.result.text:
		logging.warning("Trouble reaching API, waiting a bit")
		time.sleep(1.5)
		return True # retry

	if "Too Many Requests" in e.result.text:
		real_d = json.loads(e.result.text)["parameters"]["retry_after"]
		d = min(real_d, 45) # sometimes we get 100 or even 2000, which seems too high, so don't trust this value too much
		logging.warning("API rate limit hit, waiting for %ds (was %d)", d, real_d)
		# FIXME: ratelimits are not necessarily global for our bot account, but can also
		# be specific to the user we're trying to send to.
		# If this happens then there's no mechanism to put this "back" and deliver other queued stuff instead.
		time.sleep(d)
		return True # retry

	# silently ignore these
	ignoremsgs = ("VOICE_MESSAGES_FORBIDDEN", "message to delete not found")
	if any(msg in e.result.text for msg in ignoremsgs):
		return False

	logging.debug("API exception: %s", e.result.text)
	return False

####

# Event receiver: handles all things the core decides to do "on its own":
# e.g. karma notifications, deletion of messages, signed messages
# This does *not* include direct replies to commands or relaying of messages.

@core.registerReceiver
class MyReceiver(core.Receiver):
	@staticmethod
	def reply(m, msid, who, except_who, reply_msid):
		if who is not None:
			return send_to_single(m, msid, who, reply_msid=reply_msid)

		for user in db.iterateUsers():
			if not user.isJoined():
				continue
			if user == except_who and not user.debugEnabled:
				continue
			send_to_single(m, msid, user, reply_msid=reply_msid)

	@staticmethod
	def delete(msids):
		msids_set = set(msids)
		# first stop actively delivering this message
		message_queue.delete(lambda item: item.msid in msids_set)
		# then delete all instances that have already been sent
		msids_owner = []
		for msid in msids:
			tmp = ch.getMessage(msid)
			msids_owner.append(None if tmp is None else tmp.user_id)
		assert len(msids_owner) == len(msids)
		# FIXME: there's a hard to avoid race condition here:
		# if a message is currently being sent, but finishes after we grab the
		# message ids it will never be deleted
		for user in db.iterateUsers():
			if not user.isJoined():
				continue

			for j, msid in enumerate(msids):
				if user.id == msids_owner[j] and not user.debugEnabled:
					continue
				id = ch.getMapping(user.id, msid)
				if id is None:
					continue
				user_id = user.id
				def f(user_id=user_id, id=id):
					delete_message_inner(user_id, id)
				# msid=None here since this is a deletion, not a message being sent
				put_into_queue(user, None, f)
		# drop the mappings for this message so the id doesn't end up used e.g. for replies
		for msid in msids_set:
			ch.deleteMappings(msid)

	@staticmethod
	def pin(msids):
		for user in db.iterateUsers():
			if not user.isJoined():
				continue
			for msid in msids:
				id = ch.getMapping(user.id, msid)
				if id is None:
					continue
				user_id = user.id
				def f(user_id=user_id, id=id):
					pin_message_inner(user_id, id)
				put_into_queue(user, None, f)

	@staticmethod
	def stop_invoked(user, delete_out):
		# delete pending messages to be delivered *to* the user
		message_queue.delete(lambda item, user_id=user.id: item.user_id == user_id)
		# drop buffered album items of the leaving user
		with pending_albums_lock:
			for key, entry in list(pending_albums.items()):
				if entry["items"][0].from_user.id == user.id:
					del pending_albums[key]
		if not delete_out:
			return
		# delete all pending messages written *by* the user too
		def f(item):
			if item.msid is None:
				return False
			cm = ch.getMessage(item.msid)
			if cm is None:
				return False
			return cm.user_id == user.id
		message_queue.delete(f)

####

cmd_start = wrap_core(core.user_join)
cmd_stop = wrap_core(core.user_leave)


cmd_users = wrap_core(core.get_users)

def cmd_info(ev):
	c_user = UserContainer(ev.from_user)
	if ev.reply_to_message is None:
		return send_answer(ev, core.get_info(c_user), True)

	reply_msid = ch.findMapping(ev.from_user.id, ev.reply_to_message.message_id)
	if reply_msid is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NOT_IN_CACHE), True)
	return send_answer(ev, core.get_info_mod(c_user, reply_msid), True)

@takesArgument(optional=True)
def cmd_motd(ev: TMessage, arg):
	c_user = UserContainer(ev.from_user)

	m = core.set_system_text(c_user, "motd", arg) if arg else None
	if not m:
		m = core.get_system_text(c_user, "motd")
	send_answer(ev, m, reply_to=True)

@takesArgument(optional=True)
def cmd_privacy(ev: TMessage, arg):
	c_user = UserContainer(ev.from_user)

	m = core.set_system_text(c_user, "privacy", arg) if arg else None
	if not m:
		m = core.get_system_text(c_user, "privacy")
	send_answer(ev, m, reply_to=True)

cmd_toggledebug = wrap_core(core.toggle_debug)
cmd_togglekarma = wrap_core(core.toggle_karma)
cmd_toggletripcode = wrap_core(core.toggle_tripcode)
cmd_togglesfw = wrap_core(core.toggle_sfw)

@takesArgument(optional=True)
def cmd_tripcode(ev, arg):
	c_user = UserContainer(ev.from_user)

	if arg == "":
		send_answer(ev, core.get_tripcode(c_user))
	else:
		send_answer(ev, core.set_tripcode(c_user, arg))


def cmd_modhelp(ev):
	send_answer(ev, rp.Reply(rp.types.HELP_MODERATOR), True)

def cmd_adminhelp(ev):
	send_answer(ev, rp.Reply(rp.types.HELP_ADMIN), True)

def cmd_version(ev):
	send_answer(ev, rp.Reply(rp.types.PROGRAM_VERSION, version=VERSION), True)

cmd_source = cmd_version # alias


@takesArgument()
def cmd_modsay(ev, arg):
	c_user = UserContainer(ev.from_user)
	arg = escape_html(arg)
	return send_answer(ev, core.send_mod_message(c_user, arg), True)

@takesArgument()
def cmd_adminsay(ev, arg):
	c_user = UserContainer(ev.from_user)
	arg = escape_html(arg)
	return send_answer(ev, core.send_admin_message(c_user, arg), True)

@takesArgument()
def cmd_mod(ev, arg):
	c_user = UserContainer(ev.from_user)
	arg = arg.lstrip("@")
	send_answer(ev, core.promote_user(c_user, arg, RANKS.mod), True)

@takesArgument()
def cmd_admin(ev, arg):
	c_user = UserContainer(ev.from_user)
	arg = arg.lstrip("@")
	send_answer(ev, core.promote_user(c_user, arg, RANKS.admin), True)

@takesArgument(optional=True)
def cmd_warn(ev: TMessage, arg):
	c_user = UserContainer(ev.from_user)

	if ev.reply_to_message is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NO_REPLY), True)

	reply_msid = ch.findMapping(ev.from_user.id, ev.reply_to_message.message_id)
	if reply_msid is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NOT_IN_CACHE), True)
	r = core.warn_user(c_user, reply_msid, delete=False, reason=arg)
	send_answer(ev, r, True)

@takesArgument(optional=True)
def cmd_delete(ev: TMessage, arg):
	c_user = UserContainer(ev.from_user)

	if ev.reply_to_message is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NO_REPLY), True)

	reply_msid = ch.findMapping(ev.from_user.id, ev.reply_to_message.message_id)
	if reply_msid is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NOT_IN_CACHE), True)
	r = core.warn_user(c_user, reply_msid, delete=True, reason=arg)

@takesArgument(optional=True)
def cmd_remove(ev: TMessage, arg):
	c_user = UserContainer(ev.from_user)

	if ev.reply_to_message is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NO_REPLY), True)

	reply_msid = ch.findMapping(ev.from_user.id, ev.reply_to_message.message_id)
	if reply_msid is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NOT_IN_CACHE), True)
	r = core.delete_message(c_user, reply_msid, reason=arg)
	send_answer(ev, r, True)

cmd_cleanup = wrap_core(core.cleanup_messages)

@takesArgument()
def cmd_uncooldown(ev, arg):
	c_user = UserContainer(ev.from_user)

	oid, username = None, None
	if len(arg) < 5:
		oid = arg # usernames can't be this short -> it's an id
	else:
		username = arg

	send_answer(ev, core.uncooldown_user(c_user, oid, username), True)

@takesArgument(optional=True)
def cmd_blacklist(ev: TMessage, arg):
	c_user = UserContainer(ev.from_user)
	if ev.reply_to_message is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NO_REPLY), True)

	reply_msid = ch.findMapping(ev.from_user.id, ev.reply_to_message.message_id)
	if reply_msid is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NOT_IN_CACHE), True)
	return send_answer(ev, core.blacklist_user(c_user, reply_msid, arg), True)

# mod-only: pin a relayed message for all users
def cmd_pin(ev: TMessage):
	c_user = UserContainer(ev.from_user)

	if ev.reply_to_message is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NO_REPLY), True)

	reply_msid = ch.findMapping(ev.from_user.id, ev.reply_to_message.message_id)
	if reply_msid is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NOT_IN_CACHE), True)
	r = core.pin_message(c_user, reply_msid)
	if r and r.type != rp.types.SUCCESS: # Telegram already gives feedback for pins
		send_answer(ev, r, True)

def plusone(ev: TMessage):
	c_user = UserContainer(ev.from_user)
	if ev.reply_to_message is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NO_REPLY), True)

	reply_msid = ch.findMapping(ev.from_user.id, ev.reply_to_message.message_id)
	if reply_msid is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NOT_IN_CACHE), True)
	return send_answer(ev, core.give_karma(c_user, reply_msid), True)

# literal copy of `plusone` but substracts one instead
def minusone(ev: TMessage):
	c_user = UserContainer(ev.from_user)
	if ev.reply_to_message is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NO_REPLY), True)

	reply_msid = ch.findMapping(ev.from_user.id, ev.reply_to_message.message_id)
	if reply_msid is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NOT_IN_CACHE), True)
	return send_answer(ev, core.take_karma(c_user, reply_msid), True)

# literal copy of `plusone` but takes the karma addition as an argument
def plus_any(ev: TMessage, karma_cmd):
	c_user = UserContainer(ev.from_user)
	if ev.reply_to_message is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NO_REPLY), True)

	reply_msid = ch.findMapping(ev.from_user.id, ev.reply_to_message.message_id)
	if reply_msid is None:
		return send_answer(ev, rp.Reply(rp.types.ERR_NOT_IN_CACHE), True)
	return send_answer(ev, core.give_custom_karma(c_user, reply_msid, karma_cmd), True)

def relay(ev: TMessage):
	# buffer media album items, they get relayed together once the deadline passes
	if enable_media_albums and ev.media_group_id and ev.content_type in ("photo", "video", "document", "audio"):
		with pending_albums_lock:
			entry = pending_albums.setdefault((ev.chat.id, ev.media_group_id), {"items": []})
			entry["items"].append(ev)
			entry["deadline"] = time.monotonic() + ALBUM_BUFFER_SECONDS
		return
	# handle commands and karma giving
	if ev.content_type == "text":
		if ev.text.startswith("/"):
			c, _ = split_command(ev.text)
			if c in registered_commands.keys():
				registered_commands[c](ev)
			if printer_cmds is not None and c in printer_cmds.keys():
				if isinstance(printer_cmds[c]["value"], list):
					send_answer(ev, rp.Reply(rp.types.CUSTOM, text=chooseRandom(printer_cmds[c]["value"])), True)
				else:
					send_answer(ev, rp.Reply(rp.types.CUSTOM, text=printer_cmds[c]["value"]), True)
			if karma_cmds is not None and c in karma_cmds.keys():
				plus_any(ev, karma_cmds[c])
			return
		elif ev.text.strip() == "+1":
			return plusone(ev)
		elif allow_downvotes is True and ev.text.strip() == "-1":
			return minusone(ev)
	# manually handle signing / tripcodes for media since captions don't count for commands
	if not is_forward(ev) and ev.content_type in CAPTIONABLE_TYPES and (ev.caption or "").startswith("/"):
		c, arg = split_command(ev.caption)
		if c in ("s", "sign"):
			return relay_inner(ev, caption_text=arg, signed=True)
		elif c in ("t", "tsign"):
			return relay_inner(ev, caption_text=arg, tripcode=True)

	relay_inner(ev)

# relay the message `ev` to other users in the chat
# `caption_text` can be a FormattedMessage that overrides the caption of media
# `signed` and `tripcode` indicate if the message is signed or tripcoded respectively
def relay_inner(ev: TMessage, *, caption_text=None, signed=False, tripcode=False):
	if not is_forward(ev) and ev.content_type == "poll":
		return send_answer(ev, rp.Reply(rp.types.ERR_POLLS_UNSUPPORTED))

	is_media = is_forward(ev) or ev.content_type in MEDIA_FILTER_TYPES
	msid = core.prepare_user_message(UserContainer(ev.from_user), calc_spam_score(ev),
		is_media=is_media, signed=signed, tripcode=tripcode)
	if msid is None or isinstance(msid, rp.Reply):
		return send_answer(ev, msid) # don't relay message, instead reply

	user = db.getUser(id=ev.from_user.id)

	# check user karma for media types.
	is_sticker = ev.content_type == "sticker"
	if is_sticker and enable_stickers_min_karma and user.karma < stickers_min_karma:
		return send_answer(ev, rp.Reply(rp.types.ERR_LOW_KARMA))

	# check user karma for media types.
	is_sensitive_media = ev.content_type in ("photo", "video", "animation", "document")
	if is_sensitive_media and enable_sensitive_media_min_karma and user.karma < sensitive_media_min_karma:
		return send_answer(ev, rp.Reply(rp.types.ERR_LOW_KARMA))

	# check tripcode toggle.
	if enable_tripcode_toggle and user.toggleTripcode:
		tripcode = True

	# list to dictionary
	karma_dict = {k: v for d in (self_karma or []) for k, v in d.items()}
	# add karma if enabled.
	if self_karma and ev.content_type in karma_dict:
		c_user = UserContainer(ev.from_user)
		k_amount = karma_dict[ev.content_type]
		if k_amount != 0:
			send_answer(ev, core.give_custom_self_karma(c_user, k_amount), True)

	# for signed msgs: check user's forward privacy status first
	# FIXME? this is a possible bottleneck
	if signed:
		tchat = bot.get_chat(user.id)
		if tchat.has_private_forwards:
			return send_answer(ev, rp.Reply(rp.types.ERR_SIGN_PRIVACY))

	# apply text formatting to text or caption (if media)
	ev_tosend = ev
	force_caption = None
	if is_forward(ev):
		pass # leave message alone
	elif ev.content_type == "text" or ev.caption is not None or caption_text is not None:
		fmt = FormattedMessageBuilder(caption_text, ev.caption, ev.text)
		formatter_replace_links(ev, fmt)
		formatter_network_links(fmt)
		if signed:
			formatter_signed_message(user, fmt)
		elif tripcode:
			formatter_tripcoded_message(user, fmt)
		fmt = fmt.build()
		# either replace whole message or just the caption
		if ev.content_type == "text":
			ev_tosend = fmt or ev_tosend
		else:
			force_caption = fmt

	# find out which message is being replied to
	reply_msid = None
	if ev.reply_to_message is not None:
		reply_msid = ch.findMapping(ev.from_user.id, ev.reply_to_message.message_id)
		if reply_msid is None:
			logging.warning("Message replied to not found in cache")

	# relay message to all other users
	logging.debug("relay(): msid=%d reply_msid=%r", msid, reply_msid)
	for user2 in db.iterateUsers():
		if not user2.isJoined():
			continue
		if user2 == user and not user.debugEnabled:
			ch.saveMapping(user2.id, msid, ev.message_id)
			continue

		send_to_single(ev_tosend, msid, user2,
			reply_msid=reply_msid, force_caption=force_caption)

# relay media album `items` (all items of one media group from the same chat)
# to other users as a single native album message
# clone of relay_inner adapted for albums; keep the gate sequence in sync
def relay_album(items):
	if len(items) == 1: # defensive, Telegram sends 2+
		return relay_inner(items[0])

	# forwarded albums keep attribution and are forwarded as-is, without caption
	# processing; Telegram forwards albums atomically, so mixed albums are
	# pathological: branch on items[0]
	forwarded = is_forward(items[0]) and not should_hide_forward(items[0])

	# check for signing/tripcode commands in captions, mirroring relay()
	signed, tripcode = False, False
	sign_idx, sign_arg = -1, None
	if not forwarded:
		for idx, ev in enumerate(items):
			if not (ev.caption or "").startswith("/"):
				continue
			c, arg = split_command(ev.caption)
			if c in ("s", "sign"):
				signed = True
			elif c in ("t", "tsign"):
				tripcode = True
			else:
				continue
			sign_idx, sign_arg = idx, arg
			break

	karma_dict = {k: v for d in (self_karma or []) for k, v in d.items()}
	total_score = sum(calc_spam_score(ev) for ev in items)
	msids = core.prepare_album_message(UserContainer(items[0].from_user), total_score, len(items),
		signed=signed, tripcode=tripcode)
	if msids is None or isinstance(msids, rp.Reply):
		return send_answer(items[0], msids) # don't relay album, instead reply

	user = db.getUser(id=items[0].from_user.id)

	# check user karma for media types.
	is_sensitive_media = items[0].content_type in ("photo", "video", "document")
	if is_sensitive_media and enable_sensitive_media_min_karma and user.karma < sensitive_media_min_karma:
		return send_answer(items[0], rp.Reply(rp.types.ERR_LOW_KARMA))

	# check tripcode toggle.
	if enable_tripcode_toggle and user.toggleTripcode:
		tripcode = True

	# add self-karma if enabled.
	if self_karma and items[0].content_type in karma_dict:
		c_user = UserContainer(items[0].from_user)
		k_amount = karma_dict[items[0].content_type]
		if k_amount != 0:
			send_answer(items[0], core.give_custom_self_karma(c_user, k_amount), True)

	# for signed msgs: check user's forward privacy status first
	if signed:
		tchat = bot.get_chat(user.id)
		if tchat.has_private_forwards:
			return send_answer(items[0], rp.Reply(rp.types.ERR_SIGN_PRIVACY))

	# Telegram requires this flag to be the same for all album items
	caption_above = any(ev.show_caption_above_media for ev in items)

	# build the media list for a recipient; `sfw` marks all media as spoiler
	# for recipients who turned on SFW mode. spoilers marked by the sender are
	# kept regardless. forwarded albums are forwarded as-is, not re-sent.
	def build_album_media(sfw):
		media = []
		for j, ev in enumerate(items):
			if ev.content_type == "photo":
				photo = sorted(ev.photo, key=lambda e: e.width*e.height, reverse=True)[0]
				m = telebot.types.InputMediaPhoto(photo.file_id)
			elif ev.content_type == "document":
				m = telebot.types.InputMediaDocument(ev.document.file_id)
			elif ev.content_type == "audio":
				m = telebot.types.InputMediaAudio(ev.audio.file_id)
			else:
				m = telebot.types.InputMediaVideo(ev.video.file_id)
			# apply text formatting to captions; sign/tripcode goes on the item
			# carrying the command, or on the first item for the tripcode toggle
			base = sign_arg if j == sign_idx else ev.caption
			if base is not None:
				fmt = FormattedMessageBuilder(base)
				formatter_replace_links(ev, fmt)
				formatter_network_links(fmt)
				if j == sign_idx or (tripcode and sign_idx < 0 and j == 0):
					if signed:
						formatter_signed_message(user, fmt)
					elif tripcode:
						formatter_tripcoded_message(user, fmt)
				fmt = fmt.build()
				if fmt is not None:
					m.caption = fmt.content
					if fmt.html:
						m.parse_mode = "HTML"
				else:
					m.caption = base # plain caption, no formatting was needed
			if caption_above:
				m.show_caption_above_media = True
			# relay media as spoiler if the sender marked it as such,
			# or spoiler all media for recipients who turned on SFW mode
			if ev.content_type in SPOILERABLE_TYPES and (sfw or ev.has_media_spoiler):
				m.has_spoiler = True
			media.append(m)
		return media

	media = None
	media_sfw = None
	if not forwarded:
		media = build_album_media(sfw=False)
		media_sfw = build_album_media(sfw=True)

	# relay album to all other users
	logging.debug("relay_album(): msids=%r", msids)
	from_chat = items[0].chat.id
	message_ids = [ev.message_id for ev in items]
	for user2 in db.iterateUsers():
		if not user2.isJoined():
			continue
		if user2 == user and not user.debugEnabled:
			for msid, ev2 in zip(msids, items):
				ch.saveMapping(user2.id, msid, ev2.message_id)
			continue

		if forwarded:
			send_album_to_single(user2, msids, forward=(from_chat, message_ids))
		else:
			# resolve the recipient's SFW setting before queueing,
			# since the send thread processes items later
			send_album_to_single(user2, msids, media_sfw if user2.toggleSfw else media)

def flush_pending_albums():
	with pending_albums_lock:
		now = time.monotonic()
		ready = [(k, entry) for k, entry in pending_albums.items() if entry["deadline"] <= now]
		for k, _ in ready:
			del pending_albums[k]
	for _, entry in ready:
		entry["items"].sort(key=lambda ev: ev.message_id)
		try:
			relay_album(entry["items"])
		except Exception as e:
			logging.error("Exception raised while relaying media album: %s", e)

@takesArgument()
def cmd_sign(ev: TMessage, arg):
	ev.text = arg
	relay_inner(ev, signed=True)

cmd_s = cmd_sign # alias

@takesArgument()
def cmd_tsign(ev: TMessage, arg):
	ev.text = arg
	relay_inner(ev, tripcode=True)

cmd_t = cmd_tsign # alias

def message_reaction(ev: telebot.types.MessageReactionUpdated):
	if ev.chat.type != "private" or ev.user is None:
		return
	c_user = UserContainer(ev.user)
	# treat a :+1: reaction as an upvote
	match = lambda r: r.type == "emoji" and "\U0001F44D" in r.emoji
	if not any(match(r) for r in ev.old_reaction) and any(match(r) for r in ev.new_reaction):
		# make up a Message so the reply code can work as usual
		fake_ev = telebot.types.Message(ev.message_id, ev.user, 0, ev.chat, "dummy", {}, "")
		reply_msid = ch.findMapping(ev.chat.id, ev.message_id)
		if reply_msid is None:
			return send_answer(fake_ev, rp.Reply(rp.types.ERR_NOT_IN_CACHE), True)
		return send_answer(fake_ev, core.give_karma(c_user, reply_msid), True)
