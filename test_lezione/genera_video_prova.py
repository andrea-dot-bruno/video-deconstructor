"""Genera un video di prova (circa 2 minuti) che simula una lezione:
voce sintetica italiana (SAPI, voce "Elsa") + schermate di codice C# stile Visual Studio,
con una finta webcam in basso a destra e fasi di "digitazione" del codice.

Uso: python genera_video_prova.py [cartella_uscita]
Richiede: ffmpeg nel PATH, Pillow, comtypes (solo per la voce).
"""
import os
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 1920, 1080
EDITOR = (0, 40, 1600, 1000)  # x, y, larghezza, altezza dell'area editor

PARLATO = [
    "Buongiorno a tutti. Oggi vediamo come proteggere una Web API in ASP.NET Core con i token JWT.",
    "Per prima cosa apriamo il file Program punto cs e registriamo l'autenticazione JwtBearer "
    "tramite la dependency injection.",
    "La chiave di firma è una SymmetricSecurityKey, che leggiamo da IConfiguration. "
    "In sviluppo la teniamo negli user secrets e non in appsettings.",
    "Adesso scriviamo il controller. Notate l'attributo Authorize con una policy basata sui claims.",
    "Il DTO di login viene validato con FluentValidation prima di arrivare al controller.",
    "Infine proviamo tutto con Swagger e con Postman, passando il token nell'intestazione Authorization.",
    "Nella prossima lezione collegheremo Entity Framework e il DbContext, e poi vedremo Azure Entra con OpenID Connect.",
]

CODICE = [
    ("Program.cs", """using Microsoft.AspNetCore.Authentication.JwtBearer;
using Microsoft.IdentityModel.Tokens;
using System.Text;

var builder = WebApplication.CreateBuilder(args);

builder.Services.AddControllers();
builder.Services.AddEndpointsApiExplorer();
builder.Services.AddSwaggerGen();

var key = builder.Configuration["Jwt:Key"];
builder.Services
    .AddAuthentication(JwtBearerDefaults.AuthenticationScheme)
    .AddJwtBearer(options =>
    {
        options.TokenValidationParameters = new TokenValidationParameters
        {
            ValidateIssuer = true,
            ValidateAudience = true,
            ValidIssuer = builder.Configuration["Jwt:Issuer"],
            ValidAudience = builder.Configuration["Jwt:Audience"],
            IssuerSigningKey = new SymmetricSecurityKey(Encoding.UTF8.GetBytes(key!))
        };
    });

var app = builder.Build();
app.UseAuthentication();
app.UseAuthorization();
app.MapControllers();
app.Run();"""),
    ("AuthController.cs", """using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;

namespace Unicam.Esempio.Controllers;

[ApiController]
[Route("api/[controller]")]
public class AuthController : ControllerBase
{
    private readonly ITokenService _tokenService;

    public AuthController(ITokenService tokenService)
    {
        _tokenService = tokenService;
    }

    [HttpPost("login")]
    [AllowAnonymous]
    public IActionResult Login([FromBody] LoginDto dto)
    {
        var token = _tokenService.CreaToken(dto.Email);
        return Ok(new { token });
    }

    [HttpGet("profilo")]
    [Authorize(Policy = "SoloDocenti")]
    public IActionResult Profilo() => Ok(User.Claims.Select(c => c.Type));
}"""),
    ("LoginDtoValidator.cs", """using FluentValidation;

namespace Unicam.Esempio.Validators;

public class LoginDto
{
    public string Email { get; set; } = string.Empty;
    public string Password { get; set; } = string.Empty;
}

public class LoginDtoValidator : AbstractValidator<LoginDto>
{
    public LoginDtoValidator()
    {
        RuleFor(x => x.Email).NotEmpty().EmailAddress();
        RuleFor(x => x.Password).NotEmpty().MinimumLength(8);
    }
}"""),
    ("AppDbContext.cs", """using Microsoft.EntityFrameworkCore;

namespace Unicam.Esempio.Data;

public class AppDbContext : DbContext
{
    public AppDbContext(DbContextOptions<AppDbContext> options)
        : base(options) { }

    public DbSet<Studente> Studenti => Set<Studente>();
    public DbSet<Corso> Corsi => Set<Corso>();

    protected override void OnModelCreating(ModelBuilder modelBuilder)
    {
        modelBuilder.Entity<Studente>().HasKey(s => s.Id);
        modelBuilder.Entity<Corso>().Property(c => c.Nome).HasMaxLength(100);
    }
}"""),
]

PAROLE_CHIAVE = {"using", "var", "new", "public", "private", "readonly", "class", "namespace",
                 "return", "string", "true", "false", "protected", "override", "get", "set"}


def font(dim):
    for nome in ("consola.ttf", "cour.ttf", "DejaVuSansMono.ttf"):
        try:
            return ImageFont.truetype(nome, dim)
        except OSError:
            continue
    return ImageFont.load_default()


def disegna(nome_file, testo, righe_visibili=None):
    img = Image.new("RGB", (W, H), (45, 45, 48))
    d = ImageDraw.Draw(img)
    fm, ft = font(22), font(18)
    # barra del titolo e schede (stile Visual Studio)
    d.rectangle([0, 0, W, 40], fill=(31, 31, 31))
    d.text((12, 10), "Unicam.Esempio - Microsoft Visual Studio", font=ft, fill=(200, 200, 200))
    x0, y0, w, h = EDITOR
    d.rectangle([x0, y0, x0 + w, y0 + h], fill=(30, 30, 30))
    d.rectangle([x0, y0, x0 + 260, y0 + 30], fill=(0, 122, 204))
    d.text((x0 + 10, y0 + 5), nome_file, font=ft, fill=(255, 255, 255))
    # pannello Esplora soluzioni
    d.rectangle([x0 + w + 5, y0, W, H - 40], fill=(37, 37, 38))
    d.text((x0 + w + 15, y0 + 10), "Esplora soluzioni", font=ft, fill=(220, 220, 220))
    for i, f in enumerate(c[0] for c in CODICE):
        d.text((x0 + w + 25, y0 + 50 + i * 28), f, font=ft, fill=(180, 180, 180))
    # barra di stato
    d.rectangle([0, H - 40, W, H], fill=(0, 122, 204))
    d.text((12, H - 30), "Pronto", font=ft, fill=(255, 255, 255))
    righe = testo.split("\n")
    if righe_visibili is not None:
        righe = righe[:righe_visibili]
    y = y0 + 45
    for n, riga in enumerate(righe, 1):
        d.text((x0 + 10, y), f"{n:>3}", font=fm, fill=(43, 145, 175))
        x = x0 + 70
        for tok in riga.split(" "):
            pulito = tok.strip("();,{}[]<>!")
            colore = (86, 156, 214) if pulito in PAROLE_CHIAVE else (220, 220, 220)
            if tok.startswith('"') or tok.endswith('"'):
                colore = (214, 157, 133)
            d.text((x, y), tok, font=fm, fill=colore)
            x += d.textlength(tok + " ", font=fm)
        y += 30
    # finta webcam del docente
    d.rectangle([W - 330, H - 290, W - 10, H - 50], fill=(90, 110, 90))
    d.ellipse([W - 230, H - 260, W - 110, H - 140], fill=(230, 200, 170))
    d.text((W - 300, H - 90), "Prof. (webcam)", font=ft, fill=(255, 255, 255))
    return img


def voce(testo, wav):
    import comtypes.client as cc
    sp = cc.CreateObject("SAPI.SpVoice")
    for v in sp.GetVoices():
        if "Ital" in v.GetDescription():
            sp.Voice = v
    sp.Rate = 1
    stream = cc.CreateObject("SAPI.SpFileStream")
    stream.Open(str(wav), 3)  # SSFMCreateForWrite
    sp.AudioOutputStream = stream
    sp.Speak(testo, 8)  # SVSFIsXML: interpreta i tag <silence>

    stream.Close()


def main():
    out = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent)
    lav = out / "_lavoro"
    lav.mkdir(parents=True, exist_ok=True)
    wav = lav / "voce.wav"
    # pause lunghe tra le frasi (silenzio SAPI) per provare gli a capo del .txt
    voce(' <silence msec="2500"/> '.join(PARLATO), wav)
    durata = float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(wav)],
        capture_output=True, text=True, check=True).stdout.strip())
    print(f"Durata voce: {durata:.1f} s")

    # sequenza di schermate: per ogni file una fase di digitazione (3 passi veloci) e poi stabile
    scene = []
    per_file = durata / len(CODICE)
    k = 0
    for nome, testo in CODICE:
        n = len(testo.split("\n"))
        for frazione in (0.3, 0.6, 0.85):
            img = disegna(nome, testo, max(1, int(n * frazione)))
            p = lav / f"s{k:03d}.png"; img.save(p); k += 1
            scene.append((p, 0.8))
        img = disegna(nome, testo)
        p = lav / f"s{k:03d}.png"; img.save(p); k += 1
        scene.append((p, per_file - 2.4))
    lista = lav / "lista.txt"
    with open(lista, "w", encoding="utf-8") as f:
        for p, dur in scene:
            f.write(f"file '{p.as_posix()}'\nduration {dur:.3f}\n")
        f.write(f"file '{scene[-1][0].as_posix()}'\n")
    mp4 = out / "lezione_prova.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lista),
                    "-i", str(wav), "-vf", "fps=10,format=yuv420p", "-c:v", "libx264", "-preset", "veryfast",
                    "-crf", "20", "-c:a", "aac", "-b:a", "96k", "-shortest", str(mp4)], check=True)
    print(f"Creato {mp4}")


if __name__ == "__main__":
    main()
