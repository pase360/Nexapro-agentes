// NexaPro - agente de WhatsApp (Cloudflare Worker, plan gratis).
// Recibe los mensajes de WhatsApp, responde con el manual de cada empresa (guardado en Odoo)
// y deja las tareas que necesitan mail (pedidos, consultas al dueño, interesados) en una cola de Odoo.
// Se pega tal cual en Cloudflare (Workers & Pages > tu Worker > Edit code). No necesita instalar nada.

const CAMPOS = ["id", "name", "partner_name", "email_from", "phone", "tag_ids", "stage_id"];
const MAIL_RE = /[a-zA-Z0-9._%+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.[a-zA-Z]{2,}/;
const PREFIJO = "CL - ";

export default {
  async fetch(request, env, ctx) {
    if (request.method === "GET") {
      const u = new URL(request.url);
      if (u.searchParams.get("hub.mode") === "subscribe") {
        if (u.searchParams.get("hub.verify_token") === env.WHATSAPP_VERIFY_TOKEN) {
          return new Response(u.searchParams.get("hub.challenge"));
        }
        return new Response("token incorrecto", { status: 403 });
      }
      return new Response("NexaPro WhatsApp: funcionando");
    }
    if (request.method === "POST") {
      const cuerpo = await request.text();
      if (!(await firmaValida(cuerpo, request.headers.get("x-hub-signature-256"), env.WHATSAPP_APP_SECRET))) {
        return new Response("firma inválida", { status: 401 });
      }
      ctx.waitUntil(procesar(JSON.parse(cuerpo), env).catch((e) => avisar(env, "⚠️ WhatsApp: " + e.message)));
      return new Response("ok");
    }
    return new Response("método no permitido", { status: 405 });
  },
};

// ------------------------------------------------------------ seguridad
async function firmaValida(cuerpo, cabecera, secreto) {
  if (!secreto || !cabecera || !cabecera.startsWith("sha256=")) return false;
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey("raw", enc.encode(secreto), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sig = await crypto.subtle.sign("HMAC", key, enc.encode(cuerpo));
  const hex = [...new Uint8Array(sig)].map((b) => b.toString(16).padStart(2, "0")).join("");
  const esperado = cabecera.slice(7);
  if (hex.length !== esperado.length) return false;
  let dif = 0;
  for (let i = 0; i < hex.length; i++) dif |= hex.charCodeAt(i) ^ esperado.charCodeAt(i);
  return dif === 0;
}

// ------------------------------------------------------------ Odoo
class Odoo {
  constructor(env) {
    this.env = env;
    this.url = env.ODOO_URL.replace(/\/$/, "");
    this.ctx = env.ODOO_COMPANY_ID ? { allowed_company_ids: [parseInt(env.ODOO_COMPANY_ID, 10)] } : {};
  }
  async rpc(service, method, args) {
    const r = await fetch(this.url + "/jsonrpc", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ jsonrpc: "2.0", method: "call", id: 1, params: { service, method, args } }),
    });
    const d = await r.json();
    if (d.error) throw new Error((d.error.data && d.error.data.message) || JSON.stringify(d.error).slice(0, 200));
    return d.result;
  }
  async login() {
    this.uid = await this.rpc("common", "authenticate", [this.env.ODOO_DB, this.env.ODOO_USER, this.env.ODOO_API_KEY, {}]);
    if (!this.uid) throw new Error("Odoo no aceptó los datos de acceso");
  }
  call(modelo, metodo, args = [], kw = {}) {
    if (Object.keys(this.ctx).length) kw.context = this.ctx;
    return this.rpc("object", "execute_kw", [this.env.ODOO_DB, this.uid, this.env.ODOO_API_KEY, modelo, metodo, args, kw]);
  }
  buscar(modelo, dominio, campos, limite = 0, orden = null) {
    const kw = { fields: campos };
    if (limite) kw.limit = limite;
    if (orden) kw.order = orden;
    return this.call(modelo, "search_read", [dominio], kw);
  }
  escribir(modelo, ids, valores) { return this.call(modelo, "write", [ids, valores]); }
  async param(nombre, def = null) {
    const v = await this.call("ir.config_parameter", "get_param", ["nexapro." + nombre]);
    return v || def;
  }
  setParam(nombre, valor) { return this.call("ir.config_parameter", "set_param", ["nexapro." + nombre, String(valor)]); }
  async nota(leadId, texto) {
    try {
      const html = "<p>" + texto.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;") + "</p>";
      await this.call("crm.lead", "message_post", [[leadId]], { body: html });
    } catch (e) { /* la nota es un extra */ }
  }
  async etapa(nombre) {
    const r = await this.buscar("crm.stage", [["name", "=", PREFIJO + nombre]], ["id"], 1);
    return r.length ? r[0].id : null;
  }
}

// ------------------------------------------------------------ mensajes
async function procesar(cuerpo, env) {
  const odoo = new Odoo(env);
  await odoo.login();
  for (const entrada of cuerpo.entry || []) {
    for (const cambio of entrada.changes || []) {
      for (const msg of (cambio.value && cambio.value.messages) || []) {
        await mensaje(odoo, env, msg);
      }
    }
  }
}

async function buscarLead(odoo, numero) {
  const ult = numero.slice(-8);
  try {
    const r = await odoo.buscar("crm.lead", ["|", ["phone_sanitized", "ilike", ult], ["phone", "ilike", ult]], CAMPOS, 1, "write_date desc");
    if (r.length) return r[0];
  } catch (e) { /* el campo puede no existir: seguimos con el plan B */ }
  const cand = await odoo.buscar("crm.lead", [["phone", "ilike", numero.slice(-4)]], CAMPOS, 30);
  return cand.find((l) => (l.phone || "").replace(/\D/g, "").endsWith(ult)) || null;
}

function limpiarHtml(t) { return (t || "").replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim(); }

function comoFunciona(env) {
  const n = env.EMPRESA_NOMBRE || "NexaPro";
  const cuota = "$" + String(parseInt(env.CUOTA_DEFAULT || "10000", 10)).replace(/\B(?=(\d{3})+(?!\d))/g, ".");
  return `${n} consigue clientes para su empresa y los administra. Cómo funciona: 1) Usted nos cuenta qué ofrece, sus zonas, precios y condiciones (un cuestionario corto por mail). ` +
    "2) Buscamos empresas y personas que necesiten su servicio y las contactamos. " +
    "3) Respondemos sus dudas con la información que usted nos dio; si no sabemos algo, se lo consultamos y guardamos la respuesta. " +
    "4) Cuando alguien quiere contratar, le enviamos sus datos para que lo atienda. " +
    "5) Los pedidos siguientes de ese cliente nos llegan a nosotros y se los derivamos. " +
    `6) Usted paga un abono mensual fijo por cada cliente que le consigamos y que siga siendo su cliente (referencia: ${cuota} por mes por cliente), tenga o no pedidos ese mes; si no hay clientes, no paga nada. Las condiciones exactas están en el contrato. ` +
    "No necesita instalar nada ni usar ninguna aplicación.";
}

function manualTexto(e, aprendido) {
  let t = `Empresa: ${e.nombre}\nQué ofrece: ${e.que_ofrece || ""}\n`;
  for (const [k, v] of Object.entries(e.manual || {})) t += `${k}: ${Array.isArray(v) ? v.join(", ") : v}\n`;
  if (aprendido.length) t += "\nRespuestas confirmadas por el dueño:\n" + aprendido.map((a) => `- ${a.p} -> ${a.r}`).join("\n");
  return t;
}

async function mensaje(odoo, env, msg) {
  const numero = msg.from;
  if (msg.type !== "text") {
    await wa(env, numero, "Por ahora solo puedo leer mensajes de texto. ¿Me lo puedes escribir?");
    return;
  }
  const texto = ((msg.text && msg.text.body) || "").trim();
  const empresaNombre = env.EMPRESA_NOMBRE || "NexaPro";

  // 1) ¿quién es? (por el teléfono; si no, por el mail que nos diga)
  let lead = await buscarLead(odoo, numero);
  if (!lead) {
    const m = texto.match(MAIL_RE);
    if (m) {
      const r = await odoo.buscar("crm.lead", [["email_from", "ilike", m[0]]], CAMPOS, 1);
      if (r.length) {
        lead = r[0];
        if (!lead.phone) await odoo.escribir("crm.lead", [lead.id], { phone: "+" + numero });
      }
    }
  }
  if (!lead) {
    await avisar(env, `📱 Escribió un número que no está en el CRM (${numero}): ${texto.slice(0, 200)}`);
    await wa(env, numero, `Hola, soy el asistente virtual de ${empresaNombre}. ¿Con qué mail te escribimos antes? Así te ubico y te ayudo.`);
    return;
  }

  // 2) ¿para qué empresa / embudo?
  const tags = (await odoo.buscar("crm.tag", [["id", "in", lead.tag_ids]], ["name"])).map((t) => t.name);
  const tipo = tags.includes("TIPO:EMPRESA") ? "A" : "B";
  const slug = (tags.find((t) => t.startsWith("EMPRESA:")) || "").slice(8);
  let empresa = null, aprendido = [];
  if (tipo === "B") {
    empresa = JSON.parse((await odoo.param("empresa." + slug, "{}")) || "{}");
    if (!empresa.slug) { await avisar(env, `⚠️ WhatsApp: el contacto ${lead.name} no tiene empresa cliente (${slug}).`); return; }
    aprendido = JSON.parse(await odoo.param("aprendido." + slug, "[]"));
  } else {
    aprendido = JSON.parse(await odoo.param("aprendido._propio", "[]"));
  }
  const nombre = lead.partner_name || lead.name;
  const etapaActual = (lead.stage_id && lead.stage_id[1]) || "";
  await odoo.nota(lead.id, "WhatsApp - Escribió: " + texto.slice(0, 1500));

  // 3) baja
  if (/\b(baja|stop)\b/i.test(texto.slice(0, 200))) {
    const et = await odoo.etapa("No contactar");
    if (et) await odoo.escribir("crm.lead", [lead.id], { stage_id: et });
    await wa(env, numero, "Listo, no le enviaremos más mensajes. Disculpe las molestias.");
    return;
  }

  // 4) cliente ya pasado a la empresa: es un pedido -> se deriva (el mail lo manda el agente de GitHub)
  if (tipo === "B" && [PREFIJO + "Pasado a la empresa", PREFIJO + "Activo"].includes(etapaActual)) {
    await encolar(odoo, env, { tipo: "pedido", lead: lead.id, slug, texto, numero });
    await wa(env, numero, `Recibimos su pedido y se lo pasamos a ${empresa.nombre}, que se pondrá en contacto con usted a la brevedad.`);
    await odoo.nota(lead.id, "WhatsApp - Pedido derivado a la empresa.");
    await avisar(env, `📦 Pedido por WhatsApp de ${nombre}, derivado a ${empresa.nombre}.`);
    return;
  }

  // 5) conversación normal con IA
  const hist = (await odoo.buscar("mail.message", [["model", "=", "crm.lead"], ["res_id", "=", lead.id]], ["body"], 6, "id desc"))
    .reverse().map((n) => "- " + limpiarHtml(n.body).slice(0, 300)).join("\n");
  let quien, info, pedir;
  if (empresa) {
    quien = `posibles clientes de ${empresa.nombre}`;
    info = "MANUAL:\n" + manualTexto(empresa, aprendido);
    const datos = ((empresa.manual || {}).datos_para_pedido || []).join(", ");
    pedir = `Si la intención es 'interesado', pídele estos datos: ${datos}.`;
  } else {
    quien = "dueños de empresas a quienes les ofrecemos nuestro servicio de conseguir clientes";
    info = "OFERTA:\n" + comoFunciona(env) + " No se garantiza una cantidad de clientes." +
      ((await odoo.param("oferta")) ? "\nDatos adicionales: " + (await odoo.param("oferta")) : "") +
      (aprendido.length ? "\nRespuestas confirmadas:\n" + aprendido.map((a) => `- ${a.p} -> ${a.r}`).join("\n") : "");
    pedir = "Si la intención es 'interesado', dile que le enviaremos por mail un breve cuestionario para empezar.";
  }
  const sistema = `Eres el asistente virtual de ${empresaNombre}, que atiende por WhatsApp a ${quien}. Respondes SOLO con la información dada. ` +
    "Nunca inventes precios, plazos ni condiciones. Si algo no está en la información, NO lo inventes: ponlo en pregunta_al_dueno. " +
    "Español, mensajes cortos y amables, como en un chat. Si te preguntan, reconoces que eres un asistente virtual.";
  const prompt = `${info}\n\nHISTORIAL RECIENTE:\n${hist}\n\nMensaje nuevo de ${nombre} por WhatsApp:\n${texto}\n\n` +
    'Devuelve JSON: {"intencion":"interesado|duda|rechazo|otro","respuesta":"mensaje de respuesta","pregunta_al_dueno":null}. ' +
    `Si hay pregunta_al_dueno (texto concreto), 'respuesta' debe decir que lo consultas y responderás en breve. ${pedir}`;
  const r = await gemini(env, prompt, sistema);
  const intencion = r.intencion || "otro";
  const nuevaEtapa = { interesado: "Interesado", rechazo: "Perdido" }[intencion] || "Respondió";
  const et = await odoo.etapa(nuevaEtapa);
  if (et) await odoo.escribir("crm.lead", [lead.id], { stage_id: et });
  await wa(env, numero, r.respuesta);
  await odoo.nota(lead.id, "WhatsApp - Respuesta enviada: " + r.respuesta.slice(0, 1500));
  if (r.pregunta_al_dueno) await encolar(odoo, env, { tipo: "pregunta", lead: lead.id, slug: empresa ? slug : "_propio", pregunta: r.pregunta_al_dueno, texto, numero, asunto: "WhatsApp" });
  if (intencion === "interesado") {
    await encolar(odoo, env, { tipo: "interesado", lead: lead.id, slug, embudo: tipo, texto, numero });
    await avisar(env, `🔥 ${nombre} está interesado (por WhatsApp). Dijo: ${texto.slice(0, 200)}`);
  } else if (intencion === "rechazo") {
    await avisar(env, `👎 ${nombre} dijo que no (por WhatsApp).`);
  }
}

// ------------------------------------------------------------ cola de tareas para el agente de GitHub (el que manda mails)
async function encolar(odoo, env, evento) {
  const id = Date.now() + "-" + Math.random().toString(36).slice(2, 7);
  await odoo.setParam("wa_cola." + id, JSON.stringify(evento));
  // opcional: avisarle ya mismo a GitHub para que procese la cola sin esperar la próxima hora
  if (env.GITHUB_TOKEN && env.GITHUB_REPO) {
    try {
      await fetch(`https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/agentes.yml/dispatches`, {
        method: "POST",
        headers: { Authorization: "Bearer " + env.GITHUB_TOKEN, Accept: "application/vnd.github+json", "User-Agent": "nexapro-whatsapp", "Content-Type": "application/json" },
        body: JSON.stringify({ ref: env.GITHUB_BRANCH || "main", inputs: { tarea: "respuestas" } }),
      });
    } catch (e) { /* si falla, se procesa en la próxima corrida horaria */ }
  }
}

// ------------------------------------------------------------ servicios externos
async function wa(env, numero, texto) {
  const v = env.WHATSAPP_API_VERSION || "v23.0";
  const r = await fetch(`https://graph.facebook.com/${v}/${env.WHATSAPP_PHONE_ID}/messages`, {
    method: "POST",
    headers: { Authorization: "Bearer " + env.WHATSAPP_TOKEN, "Content-Type": "application/json" },
    body: JSON.stringify({ messaging_product: "whatsapp", to: numero, type: "text", text: { body: String(texto).slice(0, 4000) } }),
  });
  if (!r.ok) throw new Error(`WhatsApp respondió ${r.status}: ${(await r.text()).slice(0, 200)}`);
}

// Google retira modelos de Gemini seguido. Antes de usar la IA se le pregunta a Google qué modelos hay HOY,
// se elige el mejor "flash" estable y, si uno falla (retirado, sin cupo gratis, etc.), se prueba el siguiente.
let MODELOS = null, MODELOS_HORA = 0, MODELO_BUENO = null, YA_AVISADO = false;

async function modelosDisponibles(env) {
  if (MODELOS && Date.now() - MODELOS_HORA < 6 * 3600 * 1000) return MODELOS;      // se vuelve a preguntar cada 6 horas
  const hallados = [];
  try {
    let token = "";
    for (let k = 0; k < 5; k++) {
      const r = await fetch("https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000" + (token ? "&pageToken=" + token : ""),
        { headers: { "x-goog-api-key": env.GEMINI_API_KEY } });
      if (!r.ok) break;
      const d = await r.json();
      for (const m of d.models || []) {
        const n = m.name.replace("models/", "");
        const mt = /^gemini-(\d+(?:\.\d+)?)-flash(-lite)?$/.exec(n);      // solo versiones estables: sin preview, image, tts, live...
        if (mt && (m.supportedGenerationMethods || []).includes("generateContent")) hallados.push([mt[2] ? 0 : 1, parseFloat(mt[1]), n]);
      }
      token = d.nextPageToken || "";
      if (!token) break;
    }
  } catch (e) { /* si no se puede pedir la lista, queda el modelo de respaldo */ }
  hallados.sort((a, b) => (b[0] - a[0]) || (b[1] - a[1]));      // primero los "flash" normales (versión más nueva), después los "lite"
  MODELOS = hallados.map((h) => h[2]).concat(["gemini-flash-latest"]);
  MODELOS_HORA = Date.now();
  return MODELOS;
}

async function gemini(env, prompt, sistema) {
  const todos = ((env.GEMINI_MODEL ? [env.GEMINI_MODEL] : []).concat(await modelosDisponibles(env)));
  const candidatos = [...new Set(todos)];
  const orden = (MODELO_BUENO ? [MODELO_BUENO] : []).concat(candidatos.filter((m) => m !== MODELO_BUENO));
  const cuerpo = JSON.stringify({
    contents: [{ role: "user", parts: [{ text: prompt }] }],
    systemInstruction: { parts: [{ text: sistema }] },
    generationConfig: { responseMimeType: "application/json" },
  });
  let ultimo = "";
  for (const modelo of orden) {
    let r = null;
    for (let i = 0; i < 2; i++) {
      r = await fetch(`https://generativelanguage.googleapis.com/v1beta/models/${modelo}:generateContent`,
        { method: "POST", headers: { "x-goog-api-key": env.GEMINI_API_KEY, "Content-Type": "application/json" }, body: cuerpo });
      if ([500, 503].includes(r.status)) { await new Promise((ok) => setTimeout(ok, 3000 * (i + 1))); continue; }
      break;
    }
    if (!r.ok) { ultimo = `${modelo}: ${r.status}`; continue; }                  // retirado, sin cupo o no sirve: pruebo el siguiente
    try {
      const d = await r.json();
      const t = d.candidates[0].content.parts.map((p) => p.text || "").join("").trim().replace(/^```(?:json)?|```$/gm, "").trim();
      const salida = JSON.parse(t);
      if (env.GEMINI_MODEL && modelo !== env.GEMINI_MODEL && !YA_AVISADO) {
        YA_AVISADO = true;
        await avisar(env, `⚠️ El modelo de Gemini que pusiste en GEMINI_MODEL (${env.GEMINI_MODEL}) ya no funciona. Estoy usando ${modelo}. Borra GEMINI_MODEL y el agente elige solo el mejor disponible.`);
      }
      MODELO_BUENO = modelo;
      return salida;
    } catch (e) { ultimo = `${modelo}: respuesta inválida`; }
  }
  throw new Error("Gemini no respondió con ningún modelo (límite del plan gratis o servicio caído). Último error: " + ultimo);
}

async function avisar(env, texto) {
  if (!env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) return;
  await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ chat_id: env.TELEGRAM_CHAT_ID, text: texto.slice(0, 4000) }),
  });
}
