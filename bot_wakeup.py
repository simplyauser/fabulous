import os
import asyncio
import random
import json
import discord
from discord import app_commands
from discord.ext import commands
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PARIS = ZoneInfo("Europe/Paris")

GUILD_ID       = 1553891726710677554
LOG_CH_ID      = 1574899155581542572
CONCURRENCY    = 5
ADMIN_ID       = 1348347939474374786   # seul autorisé à /punition
DATA_FILE      = "data.json"

intents = discord.Intents.all()
bot = commands.Bot(command_prefix="=", intents=intents, help_command=None)
tree = bot.tree

# { user_id: datetime (UTC) jusqu'à quand il est puni }
punitions: dict[int, datetime] = {}
# { user_id: [ {"durée": str, "fin": str (ISO), "par": int, "le": str (ISO)} ] }
historique: dict[int, list[dict]] = {}


# ─── Persistance JSON ─────────────────────────────────────────────────────────

def sauvegarder():
    data = {
        "punitions": {
            str(uid): fin.isoformat()
            for uid, fin in punitions.items()
        },
        "historique": {
            str(uid): [
                {**s, "fin": s["fin"].isoformat(), "le": s["le"].isoformat()}
                for s in entries
            ]
            for uid, entries in historique.items()
        },
    }
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def charger():
    if not os.path.exists(DATA_FILE):
        return
    with open(DATA_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    now = datetime.now(timezone.utc)

    def parse_dt(iso: str) -> datetime:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt

    for uid_str, iso in data.get("punitions", {}).items():
        fin = parse_dt(iso)
        if fin > now:
            punitions[int(uid_str)] = fin
            print(f"[charger] puni rechargé : {uid_str} jusqu'à {fin}")
        else:
            print(f"[charger] puni expiré ignoré : {uid_str} (fin={fin})")

    for uid_str, entries in data.get("historique", {}).items():
        historique[int(uid_str)] = [
            {**s, "fin": parse_dt(s["fin"]), "le": parse_dt(s["le"])}
            for s in entries
        ]
    print(f"[charger] {len(punitions)} punition(s) active(s), {sum(len(v) for v in historique.values())} entrée(s) historique")

DUREES = {
    "5 minutes":  timedelta(minutes=5),
    "30 minutes": timedelta(minutes=30),
    "1 heure":    timedelta(hours=1),
    "6 heures":   timedelta(hours=6),
    "1 jour":     timedelta(days=1),
    "1 semaine":  timedelta(weeks=1),
    "1 mois":     timedelta(days=30),
}


def est_puni(user_id: int) -> datetime | None:
    """Retourne la fin de punition si toujours actif, sinon None."""
    fin = punitions.get(user_id)
    if fin and datetime.now(timezone.utc) < fin:
        return fin
    # expirée : on nettoie
    if fin:
        del punitions[user_id]
        sauvegarder()
    return None


def fmt_fin(fin: datetime) -> str:
    delta = fin - datetime.now(timezone.utc)
    total = int(delta.total_seconds())
    if total < 60:
        return f"{total} secondes"
    if total < 3600:
        return f"{total // 60} minutes"
    if total < 86400:
        return f"{total // 3600} heures"
    return f"{total // 86400} jours"


# ─── Choix de durée pour l'autocomplete ───────────────────────────────────────

async def autocomplete_duree(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    return [
        app_commands.Choice(name=k, value=k)
        for k in DUREES
        if current.lower() in k.lower()
    ]


# ─── EVENTS ───────────────────────────────────────────────────────────────────

@bot.event
async def on_ready():
    charger()
    guild = discord.Object(id=GUILD_ID)
    tree.copy_global_to(guild=guild)
    await tree.sync(guild=guild)
    print(f"Connecté : {bot.user} ({len(punitions)} punition(s) active(s) rechargée(s))")


@bot.event
async def on_guild_join(guild):
    if guild.id != GUILD_ID:
        await guild.leave()


# ─── /wakeup ─────────────────────────────────────────────────────────────────

@tree.command(name="wakeup", description="Wakeup un membre", guild=discord.Object(id=GUILD_ID))
@app_commands.describe(user="Le membre à wakeup", message="Message personnalisé (optionnel)")
async def wakeup(interaction: discord.Interaction, user: discord.Member, message: str = None):
    if interaction.guild_id != GUILD_ID:
        return

    # Vérification punition
    fin = est_puni(interaction.user.id)
    if fin:
        await interaction.response.send_message(
            f"Vous êtes punis pendant **{fmt_fin(fin)}**, vous ne pouvez donc plus faire de commande force sah.",
            ephemeral=False,
        )
        return

    await interaction.response.send_message("Wakeup lancé.", ephemeral=True)

    msg = message if message else f"Réveille-toi ! C'est {interaction.user.mention} qui te l'ordonne."
    vcs = list(interaction.guild.voice_channels)
    dm  = await user.create_dm()

    log_ch = interaction.guild.get_channel(LOG_CH_ID)
    if log_ch:
        e = discord.Embed(color=0xFAA61A, timestamp=datetime.now(PARIS))
        e.title = "🔔 Wakeup utilisé"
        e.add_field(name="Auteur", value=interaction.user.mention, inline=False)
        e.add_field(name="Cible",  value=user.mention,             inline=False)
        e.add_field(name="Durée",  value="30 s",                   inline=False)
        if message:
            e.add_field(name="Message", value=message, inline=False)
        await log_ch.send(embed=e)

    stop = asyncio.Event()

    async def send_one():
        while not stop.is_set():
            try:
                await dm.send(msg)
            except discord.HTTPException as e:
                if e.status == 429:
                    await asyncio.sleep(e.retry_after)
                    continue
            except Exception:
                pass
            await asyncio.sleep(1.0)

    async def spam_mp():
        tasks = [asyncio.create_task(send_one()) for _ in range(CONCURRENCY)]
        await asyncio.sleep(30)
        stop.set()
        for t in tasks:
            t.cancel()

    async def spam_vocal():
        end = asyncio.get_event_loop().time() + 30
        while asyncio.get_event_loop().time() < end:
            if user.voice and vcs:
                try:
                    await user.move_to(random.choice(vcs))
                except Exception:
                    pass
            await asyncio.sleep(0.3)
        try:
            await user.move_to(None)
        except Exception:
            pass

    asyncio.create_task(spam_mp())
    asyncio.create_task(spam_vocal())


# ─── /mp ──────────────────────────────────────────────────────────────────────

@tree.command(name="mp", description="Envoyer un MP anonyme à un membre", guild=discord.Object(id=GUILD_ID))
@app_commands.describe(user="Le membre", message="Le message à envoyer")
async def mp(interaction: discord.Interaction, user: discord.Member, message: str):
    if interaction.guild_id != GUILD_ID:
        return

    # Vérification punition
    fin = est_puni(interaction.user.id)
    if fin:
        await interaction.response.send_message(
            f"Vous êtes punis pendant **{fmt_fin(fin)}**, vous ne pouvez donc plus faire de commande force sah.",
            ephemeral=False,
        )
        return

    try:
        await user.send(message)
        await interaction.response.send_message("Message envoyé.", ephemeral=True)
    except discord.Forbidden:
        await interaction.response.send_message("Impossible d'envoyer le MP (DMs fermés).", ephemeral=True)
        return

    log_ch = interaction.guild.get_channel(LOG_CH_ID)
    if log_ch:
        e = discord.Embed(color=0x7289DA, timestamp=datetime.now(PARIS))
        e.title = "✉️ MP envoyé"
        e.add_field(name="Auteur",  value=interaction.user.mention, inline=False)
        e.add_field(name="Cible",   value=user.mention,             inline=False)
        e.add_field(name="Message", value=message,                  inline=False)
        await log_ch.send(embed=e)


# ─── /punition ────────────────────────────────────────────────────────────────

@tree.command(name="punition", description="Punir un membre (admin uniquement)", guild=discord.Object(id=GUILD_ID))
@app_commands.describe(user="Le membre à punir", duree="Durée de la punition", raison="Raison de la punition")
@app_commands.autocomplete(duree=autocomplete_duree)
async def punition(interaction: discord.Interaction, user: discord.Member, duree: str, raison: str):
    # Silencieux si pas le bon admin
    if interaction.user.id != ADMIN_ID:
        return

    if interaction.guild_id != GUILD_ID:
        return

    if duree not in DUREES:
        await interaction.response.send_message(
            "Durée invalide. Choisissez parmi les options proposées.", ephemeral=True
        )
        return

    delta = DUREES[duree]
    fin   = datetime.now(timezone.utc) + delta

    punitions[user.id] = fin

    # Enregistrement dans l'historique
    historique.setdefault(user.id, []).append({
        "durée":  duree,
        "raison": raison,
        "fin":    fin,
        "par":    interaction.user.id,
        "le":     datetime.now(timezone.utc),
    })
    sauvegarder()

    # MP à la cible
    try:
        await user.send(
            f"Vous avez été **puni** du bot Fabulous pour **{duree}** `{raison}` force sah la honte."
        )
    except discord.Forbidden:
        pass

    await interaction.response.send_message(
        f"✅ {user.mention} est puni pour **{duree}** · {raison}", ephemeral=False
    )

    # Log
    log_ch = interaction.guild.get_channel(LOG_CH_ID)
    if log_ch:
        e = discord.Embed(color=0xFF0000, timestamp=datetime.now(PARIS))
        e.title = "🔨 Punition infligée"
        e.add_field(name="Admin",  value=interaction.user.mention, inline=False)
        e.add_field(name="Cible",  value=user.mention,             inline=False)
        e.add_field(name="Durée",  value=duree,                    inline=False)
        e.add_field(name="Raison", value=raison,                   inline=False)
        await log_ch.send(embed=e)


# ─── /sanction ────────────────────────────────────────────────────────────────

@tree.command(name="sanction", description="Voir l'historique des punitions d'un membre", guild=discord.Object(id=GUILD_ID))
@app_commands.describe(user="Le membre dont voir les sanctions")
async def sanction(interaction: discord.Interaction, user: discord.Member):
    if interaction.guild_id != GUILD_ID:
        return

    entries = historique.get(user.id, [])

    e = discord.Embed(
        title=f"📋 Sanctions de {user.display_name}",
        color=0xFF6B00,
        timestamp=datetime.now(PARIS),
    )

    now = datetime.now(timezone.utc)

    if not entries:
        e.description = "Aucune sanction enregistrée."
    else:
        lines = []
        for i, s in enumerate(entries, 1):
            ts_debut = int(s["le"].timestamp())
            ts_fin   = int(s["fin"].timestamp())
            levee    = s.get("levée", False)
            active   = not levee and now < s["fin"]

            if active:
                statut = "🔴 en cours"
            elif levee:
                statut = "🟡 levée manuellement"
            else:
                statut = "✅ terminée"

            raison = s.get("raison", "aucune raison")
            lines.append(
                f"**Sanction {i}**\n"
                f"Durée   {s['durée']}\n"
                f"Raison  {raison}\n"
                f"Début   <t:{ts_debut}:f>\n"
                f"Fin     <t:{ts_fin}:f>\n"
                f"Statut  {statut}"
            )
        e.description = "\n\n".join(lines)
        e.set_footer(text=f"{len(entries)} sanction(s) au total")

    await interaction.response.send_message(embed=e)


# ─── /unpunition ──────────────────────────────────────────────────────────────

@tree.command(name="unpunition", description="Enlever la punition d'un membre (admin uniquement)", guild=discord.Object(id=GUILD_ID))
@app_commands.describe(user="Le membre à dépunir")
async def unpunition(interaction: discord.Interaction, user: discord.Member):
    # Silencieux si pas le bon admin
    if interaction.user.id != ADMIN_ID:
        return

    if interaction.guild_id != GUILD_ID:
        return

    if user.id not in punitions:
        await interaction.response.send_message(
            f"{user.mention} n'est pas puni actuellement.", ephemeral=True
        )
        return

    del punitions[user.id]

    # Marquer la dernière sanction active comme levée manuellement
    now = datetime.now(timezone.utc)
    for s in reversed(historique.get(user.id, [])):
        fin = s["fin"]
        if fin.tzinfo is None:
            fin = fin.replace(tzinfo=timezone.utc)
        if not s.get("levée", False) and fin > now:
            s["fin"]   = now
            s["levée"] = True
            break

    sauvegarder()

    # MP à la cible
    try:
        await user.send(
            "Vous pouvez de nouveau utiliser le bot **Fabulous** ceci est la fin de votre punition."
        )
    except discord.Forbidden:
        pass

    await interaction.response.send_message(
        f"✅ La punition de {user.mention} a été levée.", ephemeral=False
    )

    # Log
    log_ch = interaction.guild.get_channel(LOG_CH_ID)
    if log_ch:
        e = discord.Embed(color=0x57F287, timestamp=datetime.now(PARIS))
        e.title = "✅ Punition levée"
        e.add_field(name="Admin", value=interaction.user.mention, inline=False)
        e.add_field(name="Cible", value=user.mention,             inline=False)
        await log_ch.send(embed=e)


# ─── /clear-sanction ──────────────────────────────────────────────────────────

@tree.command(name="clear-sanction", description="Effacer toutes les sanctions d'un membre (admin uniquement)", guild=discord.Object(id=GUILD_ID))
@app_commands.describe(user="Le membre dont effacer les sanctions")
async def clear_sanction(interaction: discord.Interaction, user: discord.Member):
    if interaction.user.id != ADMIN_ID:
        return

    if interaction.guild_id != GUILD_ID:
        return

    nb = len(historique.get(user.id, []))
    if nb == 0:
        await interaction.response.send_message(
            f"{user.mention} n'a aucune sanction enregistrée.", ephemeral=True
        )
        return

    historique.pop(user.id, None)
    sauvegarder()

    await interaction.response.send_message(
        f"🗑️ {nb} sanction(s) de {user.mention} effacée(s).", ephemeral=False
    )


bot.run(os.environ["TOKEN"])
