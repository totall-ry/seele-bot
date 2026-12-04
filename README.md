# Seele Vollerei Discord Bot

A Discord bot that mimics how **Seele Vollerei** from *Honkai Impact 3rd* types and behaves. Built with Discord.py and Google Gemini.

## Features

- **Authentic Personality**: Shy, gentle, soft-spoken with occasional bold/confident moments
- **Mood System**: 8 moods (default, happy, playful, flustered, anxious, sad, tired, confident) with auto-mood based on time of day
- **Bond System**: Tracks closeness with each user (stranger → very close)
- **Lover System**: Special behavior for designated "lover" users (set via `LOVER_USER_ID` in .env)
- **Memory & Learning**: Permanent notes + facts Seele learns on her own
- **Media Support**: Images, GIFs, stickers, voice messages, videos, PDFs, text files, custom emojis
- **Scene/Roleplay**: Set a scene for immersive roleplay sessions
- **Natural Texting**: Typing delays, multi-bubble messages, realistic reading delays
- **Idle Texting**: Seele texts spontaneously after quiet periods
- **Chime-in System**: Replies to name mentions, media, or randomly chimes in
- **OOC Support**: `((double parentheses))` for out-of-character messages

## Quick Start

1. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

2. **Configure environment**:
   ```bash
   cp .env.example .env
   # Edit .env with your tokens
   ```

3. **Required .env variables**:
   ```env
   DISCORD_TOKEN=your_discord_bot_token
   GEMINI_API_KEYS=your_gemini_key_1,your_gemini_key_2
   ```

4. **Run**:
   ```bash
   python bot.py
   ```

## Commands

### `/seele` - Core Controls
| Command | Description |
|---------|-------------|
| `enable` | Let Seele text in this channel |
| `disable` | Mute Seele (keeps memory) |
| `status` | Show current settings |
| `chatter` | Tune chime-in chances, idle texting |
| `schedule` | Set timezone & sleep hours |
| `bond` | Check your bond level with Seele |
| `say` | Make Seele send an exact message |
| `nudge` | Prompt Seele to text spontaneously |
| `retry` | Delete last reply & have her answer again |
| `ping` | Bot health check |

### `/mood` - Mood Control
| Command | Description |
|---------|-------------|
| `set` | Change mood (preset or custom) |
| `reset` | Back to default |
| `auto` | Enable/disable time-based mood drift |

### `/scene` - Roleplay Scenes
| Command | Description |
|---------|-------------|
| `set` | Describe the current scene |
| `clear` | Remove scene |

### `/memory` - Memory Management
| Command | Description |
|---------|-------------|
| `view` | See recent chat history |
| `erase` | Clear chat history (keeps notes) |
| `trim` | Forget last N lines |
| `notes` | List all remembered facts |
| `remember` | Add a permanent note |
| `forget_note` | Delete a note by number |
| `export` | Download memory as text file |
| `wipe` | Erase EVERYTHING |

## Seele's Texting Style

- **1-4 short bubbles** separated by `|||`
- **Reaction → thought → question** rhythm
- **Rare emoji**: `>///<` (flustered), `^^` (happy), `T_T` (sad)
- **Stutters occasionally**: "U-um...", "E-eh?", "I-I"
- **Trails off with `...`**
- **No slang, no swearing, no narration**

## Hidden Tags (for advanced prompting)

The bot strips these from Seele's output and acts on them:
- `[REACT: 😳]` - Add emoji reaction (max 2)
- `[REMEMBER: fact]` - Learn a permanent fact (max 1 per reply)
- `[SKIP]` - Stay completely silent

## Configuration

Key environment variables (see `.env.example`):

| Variable | Default | Description |
|----------|---------|-------------|
| `GEMINI_MODEL` | `gemini-1.5-flash` | Model to use |
| `MAX_HISTORY` | `60` | Chat history lines per channel |
| `DEFAULT_CHIME_PERCENT` | `6` | % chance to chime in on normal messages |
| `DEFAULT_MEDIA_CHIME_PERCENT` | `30` | % chance to chime in on media |
| `DEFAULT_NAME_PERCENT` | `50` | % chance to reply when name mentioned |
| `CHATTER_COOLDOWN_SECONDS` | `25` | Min seconds between Seele's replies |
| `DEBOUNCE_SECONDS` | `2.5` | Wait for rapid-fire messages |
| `READ_DELAY_MIN/MAX` | `0.6/1.8` | "Reading" delay before reply |
| `TYPING_WPM` | `60` | Simulated typing speed |
| `RATE_LIMIT_PER_MIN` | `10` | Max Seele replies/channel/minute |
| `LOVER_USER_ID` | (empty) | Comma-separated user IDs for lover behavior |

## Tips for Best Results

1. **Add your own style examples** to `persona.py` → `STYLE_EXAMPLES`
2. **Set a timezone** so auto-mood and sleep schedule work correctly
3. **Use `/seele chatter`** to tune how talkative she is
4. **Set `LOVER_USER_ID`** in .env for the special lover dynamic
5. **Use `/scene set`** for roleplay sessions
6. **Add notes** with `/memory remember` for facts she should always know

## File Structure

```
seele/
├── bot.py          # Main bot, Discord events, commands
├── persona.py      # Seele's personality, prompts, mood/bond logic
├── media.py        # Media processing (images, audio, video, etc.)
├── data.json       # Persistent state (auto-saved)
├── requirements.txt
├── .env.example
└── README.md
```

## License

MIT - Feel free to modify and share.