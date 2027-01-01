import {
  ArrowDown,
  ArrowRight,
  ArrowUpRight,
  AudioLines,
  Blocks,
  Cpu,
  Github,
  Heart,
  LockKeyhole,
  Mic2,
  Monitor,
  MousePointer2,
  Network,
  Orbit,
  ScanEye,
  Shield,
  Sparkles,
  Volume2,
  Waypoints,
  Workflow,
} from "lucide-react";
import { AsciiHeroBg } from "@/components/ascii-hero-bg";
import { ChatDemo } from "@/components/chat-demo";

const repository = "https://github.com/Ayush-V2008/Ellie";
const downloadUrl = `${repository}/releases/download/v0.1.0/Ellie.zip`;
const profile = "https://github.com/Ayush-V2008";

const features = [
  {
    number: "01",
    icon: Mic2,
    title: "Talk when you want",
    text: "“Hey Ellie” wake word or F9 push-to-talk. No awkward hot-mic guessing games.",
    tags: ["Wake word", "F9 PTT"],
  },
  {
    number: "02",
    icon: AudioLines,
    title: "Local ears",
    text: "Whisper speech recognition runs on your CPU, keeping the listen-and-transcribe loop on your machine.",
    tags: ["Whisper STT", "CPU"],
  },
  {
    number: "03",
    icon: Network,
    title: "A brain with a backup",
    text: "Gemini handles conversation, with optional Ollama fallback for a local model setup.",
    tags: ["Gemini API", "Ollama optional"],
  },
  {
    number: "04",
    icon: Volume2,
    title: "Her own voice",
    text: "XTTS is the primary voice engine, with Edge TTS as a handy fallback.",
    tags: ["XTTS", "Edge TTS"],
  },
  {
    number: "05",
    icon: ScanEye,
    title: "Screen-aware, by choice",
    text: "Optional screen awareness is off by default and wrapped in privacy gates. You stay in charge.",
    tags: ["Opt-in", "Privacy gates"],
  },
  {
    number: "06",
    icon: Orbit,
    title: "ASCII with a pulse",
    text: "A little animated particle engine can turn text into a galaxy, a heart, a tree, and more.",
    tags: ["Galaxy", "Heart", "Tree"],
  },
  {
    number: "07",
    icon: Shield,
    title: "Control, with boundaries",
    text: "Safe, confirm, and dangerous action tiers. PC Control toggle, confirmation gates, and a kill switch.",
    tags: ["Tiered safety", "Kill switch"],
  },
  {
    number: "08",
    icon: Blocks,
    title: "Find the right app",
    text: "A systematic resolver for UWP, Win32, and shell apps—backed by 303 automated tests.",
    tags: ["UWP + Win32", "303 tests"],
  },
];

const pipeline = [
  { icon: Mic2, label: "Wake / PTT", note: "You start the conversation" },
  { icon: AudioLines, label: "Whisper STT", note: "Local speech-to-text" },
  { icon: Workflow, label: "Command registry", note: "Local intent routing" },
  { icon: Cpu, label: "LLM", note: "Gemini / optional Ollama" },
  { icon: Volume2, label: "TTS + GUI", note: "Voice, orb, ASCII panel" },
];

function BrandMark({ small = false }: { small?: boolean }) {
  return (
    <span
      className={`grid place-items-center rounded-full border border-acid/50 bg-acid/10 text-acid ${
        small ? "size-8" : "size-9"
      }`}
      aria-hidden="true"
    >
      <Heart size={small ? 14 : 16} fill="currentColor" strokeWidth={1.6} />
    </span>
  );
}

export default function Home() {
  return (
    <main>
      <header className="page-shell flex h-[76px] items-center justify-between">
        <a href="#" className="flex items-center gap-2.5" aria-label="Ellie home">
          <BrandMark />
          <span className="text-sm font-semibold tracking-[0.13em]">ELLIE</span>
          <span className="hidden rounded-full border border-white/10 px-2 py-1 font-mono text-[0.58rem] tracking-wider text-white/40 sm:inline">
            WINDOWS AI
          </span>
        </a>
        <nav className="hidden items-center gap-8 text-xs text-white/55 md:flex" aria-label="Main navigation">
          <a className="transition hover:text-white" href="#features">Features</a>
          <a className="transition hover:text-white" href="#architecture">How it works</a>
          <a className="transition hover:text-white" href="#download">Get Ellie</a>
        </nav>
        <a
          href={repository}
          target="_blank"
          rel="noreferrer"
          className="inline-flex items-center gap-2 rounded-full border border-white/15 px-4 py-2.5 text-xs font-medium transition hover:border-acid/50 hover:text-acid"
        >
          <Github size={14} aria-hidden="true" />
          <span className="hidden sm:inline">View on GitHub</span>
          <span className="sm:hidden">GitHub</span>
          <ArrowUpRight size={12} aria-hidden="true" />
        </a>
      </header>

      <section className="page-shell relative grid min-h-[620px] items-center gap-10 overflow-hidden pb-20 pt-10 md:min-h-[690px] md:grid-cols-[1.1fr_.9fr] md:pb-24 md:pt-12">
        <AsciiHeroBg />
        <div className="relative z-10">
          <div className="eyebrow">A little more human, a little less assistant</div>
          <h1 className="mt-7 max-w-[740px] text-[clamp(3.2rem,7.6vw,6.8rem)] font-medium leading-[0.91] tracking-[-0.075em]">
            Ellie <span className="text-acid">—</span>
            <br />
            Your Windows
            <br />
            AI Companion<span className="text-acid">.</span>
          </h1>
          <p className="mt-7 max-w-[510px] text-base leading-7 text-white/55 sm:text-lg sm:leading-8">
            Meet Ellie: a sassy, local-first voice assistant with custom TTS
            and PC control that knows when to ask first. Finally, a desktop
            sidekick with manners. Mostly.
          </p>
          <div className="mt-8 flex flex-wrap items-center gap-3">
            <a
              href="#demo"
              className="inline-flex items-center gap-2.5 rounded-full bg-acid px-5 py-3.5 text-sm font-semibold text-ink transition hover:bg-[#e6ffac]"
            >
              Try the demo
              <ArrowDown size={15} aria-hidden="true" />
            </a>
            <a
              href={repository}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-2 rounded-full border border-white/15 px-5 py-3.5 text-sm font-medium text-white/75 transition hover:border-white/35 hover:text-white"
            >
              <Github size={15} aria-hidden="true" />
              View on GitHub
            </a>
          </div>
          <div className="mt-12 flex flex-wrap items-center gap-x-6 gap-y-3 font-mono text-[0.65rem] uppercase tracking-[0.1em] text-white/35">
            <span className="flex items-center gap-2">
              <span className="size-1.5 rounded-full bg-acid" />
              Built for Windows
            </span>
            <span className="flex items-center gap-2">
              <LockKeyhole size={12} />
              Privacy-first by design
            </span>
          </div>
        </div>

        <div className="relative flex min-h-[300px] items-center justify-center md:min-h-[420px]">
          <div className="absolute right-[8%] top-[12%] font-mono text-[0.6rem] uppercase tracking-[0.16em] text-white/25">
            ELLIE / ONLINE
          </div>
          <div className="orb-shell" aria-label="A softly glowing green Ellie orb">
            <span className="orb-satellite one" />
            <span className="orb-satellite two" />
            <div className="orb-core" />
          </div>
          <div className="absolute bottom-[5%] left-[5%] flex items-center gap-3 rounded-xl border border-white/10 bg-[#111116]/80 px-4 py-3 backdrop-blur">
            <span className="grid size-8 place-items-center rounded-lg bg-violet/10 text-violet">
              <MousePointer2 size={15} />
            </span>
            <span>
              <span className="block text-xs font-medium">Your PC. Your rules.</span>
              <span className="mt-1 block font-mono text-[0.58rem] text-white/35">SAFETY GATES: ON</span>
            </span>
          </div>
          <div className="absolute right-[2%] top-[27%] hidden rounded-xl border border-white/10 bg-[#111116]/85 px-4 py-3 backdrop-blur sm:block">
            <span className="flex items-center gap-2 text-xs text-white/75">
              <Sparkles size={13} className="text-acid" />
              “Hey, I’m right here.”
            </span>
          </div>
        </div>
      </section>

      <section id="demo" className="section-rule scroll-mt-8">
        <div className="page-shell grid gap-12 py-20 md:grid-cols-[.8fr_1.2fr] md:gap-16 md:py-28">
          <div className="pt-2">
            <div className="eyebrow">A tiny taste of Ellie</div>
            <h2 className="mt-5 max-w-sm text-4xl font-medium leading-[1.04] tracking-[-0.055em] sm:text-5xl">
              Go on.
              <br />
              <span className="text-white/40">Say something.</span>
            </h2>
            <p className="mt-5 max-w-sm text-sm leading-7 text-white/50">
              This little window is chat-only. No microphone, screen peeking,
              file access, or PC controls—just Ellie being Ellie.
            </p>
            <div className="mt-8 flex items-center gap-3 border-t border-white/10 pt-5">
              <div className="grid size-9 place-items-center rounded-full border border-acid/30 bg-acid/[0.07] text-acid">
                <LockKeyhole size={15} />
              </div>
              <div>
                <div className="text-xs font-medium text-white/75">Private by default</div>
                <div className="mt-1 text-[0.7rem] text-white/40">10 messages per session + IP, each day</div>
              </div>
            </div>
          </div>
          <ChatDemo />
        </div>
      </section>

      <section id="features" className="section-rule scroll-mt-8">
        <div className="page-shell py-20 md:py-28">
          <div className="flex flex-col justify-between gap-8 sm:flex-row sm:items-end">
            <div>
              <div className="eyebrow">A desktop sidekick, not a desktop dictator</div>
              <h2 className="mt-5 max-w-2xl text-4xl font-medium leading-[1.04] tracking-[-0.055em] sm:text-5xl">
                Thoughtful by design.
                <br />
                <span className="text-white/40">Capable on purpose.</span>
              </h2>
            </div>
            <p className="max-w-[300px] text-sm leading-6 text-white/45">
              The useful bits of a voice assistant, with clear boundaries around
              what it can see and do.
            </p>
          </div>

          <div className="mt-12 grid border-l border-t border-white/10 sm:grid-cols-2 lg:grid-cols-4">
            {features.map(({ number, icon: Icon, title, text, tags }) => (
              <article
                key={number}
                className="group min-h-[245px] border-b border-r border-white/10 p-6 transition hover:bg-white/[0.025] sm:p-7"
              >
                <div className="flex items-center justify-between">
                  <span className="font-mono text-[0.62rem] text-white/30">{number}</span>
                  <Icon size={18} strokeWidth={1.5} className="text-acid/80 transition group-hover:text-acid" />
                </div>
                <h3 className="mt-8 text-lg font-medium tracking-[-0.02em]">{title}</h3>
                <p className="mt-2 text-[0.8rem] leading-6 text-white/45">{text}</p>
                <div className="mt-5 flex flex-wrap gap-1.5">
                  {tags.map((tag) => (
                    <span key={tag} className="rounded-full border border-white/[0.1] px-2 py-1 font-mono text-[0.56rem] text-white/40">
                      {tag}
                    </span>
                  ))}
                </div>
              </article>
            ))}
          </div>
        </div>
      </section>

      <section id="architecture" className="section-rule scroll-mt-8">
        <div className="page-shell py-20 md:py-28">
          <div className="grid gap-8 md:grid-cols-[.75fr_1.25fr]">
            <div>
              <div className="eyebrow">Under the hood</div>
              <h2 className="mt-5 max-w-sm text-4xl font-medium leading-[1.04] tracking-[-0.055em] sm:text-5xl">
                Your voice in.
                <br />
                <span className="text-white/40">Ellie out.</span>
              </h2>
            </div>
            <p className="max-w-xl self-end text-sm leading-7 text-white/50">
              A local-first pipeline routes commands before they reach a model.
              Speech recognition happens on your PC; approved actions pass
              through safety gates before execution.
            </p>
          </div>

          <div className="architecture-track mt-12 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5 lg:gap-4">
            {pipeline.map(({ icon: Icon, label, note }, index) => (
              <div key={label} className={`architecture-node rounded-xl border border-white/10 bg-[#111116] p-4 sm:p-5 ${index === 2 ? "safety-node" : ""}`}>
                <div className={`grid size-9 place-items-center rounded-lg ${index === 2 ? "bg-acid/10 text-acid" : "bg-white/[0.05] text-white/70"}`}>
                  <Icon size={17} strokeWidth={1.6} />
                </div>
                <div className="mt-5 text-sm font-medium">{label}</div>
                <div className="mt-1.5 text-[0.68rem] leading-5 text-white/40">{note}</div>
              </div>
            ))}
          </div>

          <div className="mt-4 grid gap-3 sm:grid-cols-3">
            <div className="flex items-center gap-3 rounded-xl border border-acid/20 bg-acid/[0.045] p-4">
              <Shield size={16} className="shrink-0 text-acid" />
              <span className="text-xs leading-5 text-white/65"><strong className="font-medium text-white">Safety gates</strong> · safe / confirm / dangerous</span>
            </div>
            <div className="flex items-center gap-3 rounded-xl border border-white/10 bg-white/[0.025] p-4">
              <Monitor size={16} className="shrink-0 text-violet" />
              <span className="text-xs leading-5 text-white/65"><strong className="font-medium text-white">PC Control toggle</strong> · disable actions on demand</span>
            </div>
            <div className="flex items-center gap-3 rounded-xl border border-white/10 bg-white/[0.025] p-4">
              <LockKeyhole size={16} className="shrink-0 text-white/70" />
              <span className="text-xs leading-5 text-white/65"><strong className="font-medium text-white">Kill switch</strong> · one clear stop</span>
            </div>
          </div>
          <p className="mt-5 flex items-center gap-2 font-mono text-[0.62rem] uppercase tracking-[0.1em] text-white/30">
            <Waypoints size={13} /> The web demo stops at chat. It does not enter this pipeline.
          </p>
        </div>
      </section>

      <section id="download" className="section-rule scroll-mt-8">
        <div className="page-shell py-20 md:py-28">
          <div className="relative overflow-hidden rounded-[1.5rem] border border-white/10 bg-[#111116] px-6 py-10 sm:px-10 sm:py-14 md:px-14">
            <div className="absolute -right-20 -top-32 size-80 rounded-full bg-violet/10 blur-[90px]" />
            <div className="relative grid items-end gap-8 md:grid-cols-[1fr_auto]">
              <div>
                <div className="eyebrow">Ready when you are</div>
                <h2 className="mt-5 max-w-xl text-4xl font-medium leading-[1.04] tracking-[-0.055em] sm:text-5xl">
                  Give your PC
                  <br />
                  <span className="text-white/40">a little personality.</span>
                </h2>
                <p className="mt-5 max-w-md text-sm leading-6 text-white/45">
                  Explore the source, see what’s new, and follow along as Ellie grows.
                  Download the Windows bootstrap preview.
                </p>
                <p className="mt-3 text-xs text-white/40">
                  Requires Python 3.13. Run setup.bat after extracting.
                </p>
              </div>
              <div className="flex flex-wrap gap-3 md:flex-col">
                <a
                  href={repository}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center justify-center gap-2 rounded-full bg-acid px-5 py-3.5 text-sm font-semibold text-ink transition hover:bg-[#e6ffac]"
                >
                  <Github size={15} />
                  Explore the repo
                  <ArrowUpRight size={14} />
                </a>
                <a
                  href={downloadUrl}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center justify-center gap-2 rounded-full border border-white/15 px-5 py-3.5 text-sm font-medium text-white/75 transition hover:border-white/35 hover:text-white"
                >
                  Download Ellie for Windows
                  <ArrowRight size={14} />
                </a>
              </div>
            </div>
          </div>

          <div className="mt-8 flex flex-col gap-4 border-b border-white/10 pb-8 text-xs sm:flex-row sm:items-center sm:justify-between">
            <div className="flex items-center gap-2.5 text-white/45">
              <Sparkles size={14} className="text-acid" />
              <span>Want the build notes?</span>
              <a
                href={`${repository}#readme`}
                target="_blank"
                rel="noreferrer"
                className="font-medium text-white underline decoration-white/25 underline-offset-4 transition hover:text-acid"
              >
                Read the project README
              </a>
            </div>
            <a href={repository} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1.5 text-white/40 transition hover:text-white">
              Ayush-V2008 / Ellie <ArrowUpRight size={12} />
            </a>
          </div>
        </div>
      </section>

      <footer className="page-shell flex flex-col gap-4 py-7 text-[0.68rem] text-white/35 sm:flex-row sm:items-center sm:justify-between">
        <a href="#" className="flex items-center gap-2.5">
          <BrandMark small />
          <span>Built by <span className="text-white/65">Ayush Vairagi</span></span>
        </a>
        <div className="flex items-center gap-5">
          <a href={`${repository}/blob/main/README.md`} target="_blank" rel="noreferrer" className="transition hover:text-white">Docs</a>
          <a href={profile} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1.5 transition hover:text-white">
            GitHub profile <ArrowUpRight size={11} />
          </a>
          <span>© {new Date().getFullYear()} Ellie</span>
        </div>
      </footer>
    </main>
  );
}
