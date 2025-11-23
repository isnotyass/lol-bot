# bot.py
import discord, asyncio, requests, json, os, time
from discord.ext import commands, tasks
import os

# ------------- CONFIG A CHANGER -------------
TOKEN = os.getenv("DISCORD_TOKEN") or "TOKEN_BOT_DISCORD"
RIOT_API_KEY = os.getenv("RIOT_API_KEY") or "CLE_API_RIOT"
CHANNEL_ID = int(os.getenv("CHANNEL_ID") or 1442109900061806706)
PLATFORM = "euw1"                 # ex: euw1, na1, kr, etc.
REGION_ROUTING = "europe"         # pour match-v5/ddragon: europe / americas / asia
CHECK_INTERVAL = 20               # secondes entre checks
# --------------------------------------------

PLAYERS_FILE = "players.json"
CHAMPION_CACHE = "champions_cache.json"

intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

# ---------- Helpers Riot / DataDragon ----------
def get_latest_ddragon_version():
    try:
        r = requests.get("https://ddragon.leagueoflegends.com/api/versions.json", timeout=10)
        if r.status_code == 200:
            versions = r.json()
            return versions[0]
    except Exception:
        pass
    return "13.1.1"  # fallback

def load_champion_map():
    # charge ou télécharge map championId -> name
    if os.path.exists(CHAMPION_CACHE):
        with open(CHAMPION_CACHE, "r", encoding="utf-8") as f:
            return json.load(f)
    version = get_latest_ddragon_version()
    url = f"https://ddragon.leagueoflegends.com/cdn/{version}/data/en_US/champion.json"
    r = requests.get(url, timeout=10)
    champ_map = {}
    if r.status_code == 200:
        data = r.json()
        for key, v in data["data"].items():
            # find numeric key via versioned static to map later (we will map via champion name -> id later)
            champ_map[v["key"]] = v["id"]  # key = idNum as string, value = champion name (e.g. "Ahri")
        with open(CHAMPION_CACHE, "w", encoding="utf-8") as f:
            json.dump(champ_map, f, ensure_ascii=False, indent=2)
    return champ_map

champion_map = load_champion_map()  # champion_map[str(championId)] -> "ChampionName"

def champion_id_to_name(champion_id):
    # champion_map uses numeric keys as strings
    return champion_map.get(str(champion_id), f"ID:{champion_id}")

# ---------- Players file management ----------
def load_players():
    if not os.path.exists(PLAYERS_FILE):
        with open(PLAYERS_FILE, "w", encoding="utf-8") as f:
            json.dump([], f, ensure_ascii=False, indent=2)
    with open(PLAYERS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)

def save_players(players):
    with open(PLAYERS_FILE, "w", encoding="utf-8") as f:
        json.dump(players, f, ensure_ascii=False, indent=2)

def find_player_by_riot(players, name, tag):
    for p in players:
        if p["riot_name"].lower() == name.lower() and p["riot_tag"].lower() == tag.lower():
            return p
    return None

def find_player_by_discord(players, discord_id):
    for p in players:
        if p["discord_id"] == discord_id:
            return p
    return None

# ---------- Riot API wrappers ----------
def get_summoner_by_name(name, platform=PLATFORM):
    url = f"https://{platform}.api.riotgames.com/lol/summoner/v4/summoners/by-name/{requests.utils.quote(name)}?api_key={RIOT_API_KEY}"
    r = requests.get(url, timeout=10)
    if r.status_code == 200:
        return r.json()
    return None

def get_active_game_by_summoner_id(summoner_id, platform=PLATFORM):
    url = f"https://{platform}.api.riotgames.com/lol/spectator/v4/active-games/by-summoner/{summoner_id}?api_key={RIOT_API_KEY}"
    r = requests.get(url, timeout=10)
    if r.status_code == 200:
        return r.json()
    return None

def get_recent_match_ids_by_puuid(puuid, count=5, routing=REGION_ROUTING):
    url = f"https://{routing}.api.riotgames.com/lol/match/v5/matches/by-puuid/{puuid}/ids?start=0&count={count}&api_key={RIOT_API_KEY}"
    r = requests.get(url, timeout=10)
    if r.status_code == 200:
        return r.json()
    return []

def get_match_by_id(match_id, routing=REGION_ROUTING):
    url = f"https://{routing}.api.riotgames.com/lol/match/v5/matches/{match_id}?api_key={RIOT_API_KEY}"
    r = requests.get(url, timeout=10)
    if r.status_code == 200:
        return r.json()
    return None

# ---------- Core monitoring task ----------
@tasks.loop(seconds=CHECK_INTERVAL)
async def monitor_games():
    players = load_players()
    if not players:
        return
    channel = bot.get_channel(CHANNEL_ID)
    if channel is None:
        print("Salon introuvable, vérifie CHANNEL_ID")
        return

    # ensure puuids are filled
    for p in players:
        if not p.get("puuid"):
            summ = get_summoner_by_name(p["riot_name"], PLATFORM)
            if summ:
                p["puuid"] = summ.get("puuid")
                p["summonerId"] = summ.get("id")
            else:
                print(f"Impossible de récupérer summoner pour {p['riot_name']}#{p['riot_tag']}")
    save_players(players)

    for p in players:
        try:
            summoner_id = p.get("summonerId")
            if not summoner_id:
                continue
            active = get_active_game_by_summoner_id(summoner_id)
            # Si en game
            if active and not p.get("is_in_game", False):
                # detect champion played by that puuid in participants
                champion_id = 0
                for part in active.get("participants", []):
                    if part.get("summonerId") == summoner_id or part.get("puuid") == p.get("puuid"):
                        champion_id = part.get("championId")
                p["is_in_game"] = True
                # NOTE: on ne peut récupérer le matchId depuis spectator -> on attend fin pour match-v5
                msg = p.get("messages", {}).get("start") or "<@{discord_id}> a lancé une game ! Champion : {champion}"
                formatted = msg.format(discord_id=p["discord_id"], champion=champion_id_to_name(champion_id))
                await channel.send(formatted)
                save_players(players)

            # Si plus en game alors qu'il l'était
            if not active and p.get("is_in_game", False):
                # On récupère le dernier match et on l'analyse pour résumé
                # On récupère les récents match ids et on compare au last_match_id pour éviter double envoi
                puuid = p.get("puuid")
                if puuid:
                    ids = get_recent_match_ids_by_puuid(puuid, count=3)
                    if ids:
                        latest = ids[0]
                        if latest != p.get("last_match_id"):
                            # fetch match details
                            match = get_match_by_id(latest)
                            if match:
                                # find participant
                                participants = match.get("info", {}).get("participants", [])
                                part = None
                                for par in participants:
                                    if par.get("puuid") == puuid:
                                        part = par
                                        break
                                if part:
                                    kills = part.get("kills", 0)
                                    deaths = part.get("deaths", 0)
                                    assists = part.get("assists", 0)
                                    cs = part.get("totalMinionsKilled", 0) + part.get("neutralMinionsKilled", 0)
                                    gold = part.get("goldEarned", 0)
                                    win = part.get("win", False)
                                    champ = part.get("championName", "")
                                    # choose template
                                    if win:
                                        msg = p.get("messages", {}).get("end_win") or "GG <@{discord_id}> — VICTOIRE ! KDA: {kills}/{deaths}/{assists}"
                                    else:
                                        msg = p.get("messages", {}).get("end_loss") or "Défaite <@{discord_id}> — KDA: {kills}/{deaths}/{assists}"
                                    formatted = msg.format(discord_id=p["discord_id"], kills=kills, deaths=deaths, assists=assists, cs=cs, gold=gold, champion=champ)
                                    await channel.send(formatted)
                                # update last_match_id
                                p["last_match_id"] = latest
                # mark as not in game
                p["is_in_game"] = False
                save_players(players)
        except Exception as e:
            print("Erreur dans monitor:", e)

# ---------- Bot commands ----------
@bot.command(name="addlol")
async def addlol(ctx, riot_tagged: str = None):
    """
    Usage: !addlol SummonerName#TAG
    Exemple: !addlol Ducon#EUW
    L'utilisateur qui exécute cette commande sera enregistré et pingé.
    """
    if riot_tagged is None or "#" not in riot_tagged:
        await ctx.send("Usage: `!addlol SummonerName#TAG` (ex: `!addlol Ducon#EUW`)")
        return
    name, tag = riot_tagged.split("#", 1)
    players = load_players()
    existing = find_player_by_riot(players, name, tag)
    if existing:
        await ctx.send(f"{name}#{tag} est déjà enregistré.")
        return
    # retrieve summoner to get puuid
    summ = get_summoner_by_name(name, PLATFORM)
    puuid = summ.get("puuid") if summ else None
    summonerId = summ.get("id") if summ else None
    entry = {
        "discord_id": ctx.author.id,
        "riot_name": name,
        "riot_tag": tag,
        "puuid": puuid,
        "summonerId": summonerId,
        "is_in_game": False,
        "last_match_id": None,
        "messages": {
            "start": "<@{discord_id}> a lancé une game ! Champion : {champion}",
            "end_win": "GG <@{discord_id}> — VICTOIRE ! KDA: {kills}/{deaths}/{assists} - {cs} CS - {gold} gold",
            "end_loss": "Défaite <@{discord_id}> — KDA: {kills}/{deaths}/{assists} - {cs} CS - {gold} gold"
        }
    }
    players.append(entry)
    save_players(players)
    await ctx.send(f"Ok {ctx.author.mention}, j'ai ajouté {name}#{tag} et je te ping quand tu joues !")

@bot.command(name="listlol")
async def listlol(ctx):
    players = load_players()
    if not players:
        await ctx.send("Aucun joueur enregistré.")
        return
    lines = []
    for p in players:
        owner = await bot.fetch_user(p["discord_id"])
        lines.append(f"{p['riot_name']}#{p['riot_tag']} — owner: {owner.mention}")
    await ctx.send("\n".join(lines))

@bot.command(name="removelol")
async def removelol(ctx, riot_tagged: str = None):
    """
    Usage:
      !removelol SummonerName#TAG  -> supprime cette entrée
      !removelol                    -> supprime l'entrée de la personne qui exécute la commande (si elle en a une)
    """
    players = load_players()
    if riot_tagged is None:
        # try remove for command author
        p = find_player_by_discord(players, ctx.author.id)
        if not p:
            await ctx.send("Tu n'as pas d'entrée enregistrée. Utilise `!removelol Summoner#TAG` pour supprimer une autre.")
            return
        players.remove(p)
        save_players(players)
        await ctx.send(f"Suppression OK pour {p['riot_name']}#{p['riot_tag']}")
        return
    if "#" not in riot_tagged:
        await ctx.send("Usage: `!removelol SummonerName#TAG`")
        return
    name, tag = riot_tagged.split("#", 1)
    p = find_player_by_riot(players, name, tag)
    if not p:
        await ctx.send("Aucune entrée trouvée.")
        return
    # only owner or admin can remove
    if p["discord_id"] != ctx.author.id and not ctx.author.guild_permissions.manage_guild:
        await ctx.send("Seul l'owner enregistré ou un admin peut supprimer cette entrée.")
        return
    players.remove(p)
    save_players(players)
    await ctx.send(f"Suppression OK pour {name}#{tag}")

# ---------- Events ----------
@bot.event
async def on_ready():
    print(f"Bot connecté: {bot.user} (id {bot.user.id})")
    if not monitor_games.is_running():
        monitor_games.start()

# ---------- Run ----------
if __name__ == "__main__":
    # ensure files exist
    if not os.path.exists(PLAYERS_FILE):
        with open(PLAYERS_FILE, "w", encoding="utf-8") as f:
            json.dump([], f)
    bot.run(TOKEN)
