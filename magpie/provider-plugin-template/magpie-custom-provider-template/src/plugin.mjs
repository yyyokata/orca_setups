import { loadConfig, configPathFromInput } from './catalog.mjs';
import {
  LOGICAL_BASE_URL,
  SDKS,
  toConfigModel,
  toProviderModel,
} from './models.mjs';

const defaultConfig = loadConfig();
const MODEL_HEADER = 'x-custom-provider-model';

function route(pathname, cfg) {
  const path = pathname.replace(/^\/v1\//, '');
  if (path === 'messages' || path === 'messages/count_tokens') {
    return { url: `${cfg.messagesBase}/${path}`, messages: true, modelBody: true };
  }
  if (path === 'chat/completions' || /^responses(?:\/.*)?$/.test(path)) {
    return {
      url: `${cfg.apiBase}/${path}`,
      messages: false,
      modelBody: path === 'chat/completions' || path === 'responses',
    };
  }
  return undefined;
}

function keyError(value) {
  if (typeof value !== 'string' || !value.trim()) {
    return 'API key is missing. Sign in through Magpie or set the configured apiKeyEnv environment variable.';
  }
  if (/\s/.test(value.trim())) return 'API key must not contain whitespace; paste the key itself only.';
  return undefined;
}

function configError(value) {
  try {
    loadConfig(value ?? '');
    return undefined;
  } catch (error) {
    return error.message;
  }
}

function errorResponse(status, type, message, messages = false) {
  return Response.json({
    ...(messages ? { type: 'error' } : {}),
    error: { type, message },
  }, { status });
}

function forwardHeaders(request, key, messages, cfg) {
  const headers = new Headers(request.headers);
  const nominated = (headers.get('connection') ?? '').split(',').map((name) => name.trim()).filter(Boolean);
  for (const name of [
    ...nominated,
    'host', 'content-length', 'connection', 'keep-alive',
    'proxy-authenticate', 'proxy-authorization', 'te', 'trailer',
    'transfer-encoding', 'upgrade', 'authorization', 'x-api-key', 'api-key', 'cookie',
    MODEL_HEADER,
  ]) headers.delete(name);
  for (const name of [...headers.keys()]) {
    if (/^x-(?:magpie|opencode)-/i.test(name)) headers.delete(name);
  }
  if (messages) {
    headers.set('x-api-key', key);
    if (!headers.has('anthropic-version')) headers.set('anthropic-version', '2023-06-01');
  } else {
    headers.delete('anthropic-version');
    headers.delete('anthropic-beta');
    headers.set('authorization', `Bearer ${key}`);
  }
  for (const [name, value] of Object.entries(cfg.extraHeaders)) headers.set(name, value);
  if (cfg.accountId && cfg.headerNames.account) headers.set(cfg.headerNames.account, cfg.accountId);
  if (cfg.projectId && cfg.headerNames.project) headers.set(cfg.headerNames.project, cfg.projectId);
  if (request.body && !headers.has('content-type')) headers.set('content-type', 'application/json');
  return headers;
}

function resolveApiKey(auth, cfg) {
  if (auth?.type === 'api' && typeof auth.key === 'string' && auth.key.trim()) {
    return auth.key.trim();
  }
  if (cfg.apiKeyEnv) {
    const fromEnv = (process.env[cfg.apiKeyEnv] ?? '').trim();
    if (fromEnv) return fromEnv;
  }
  return '';
}

function createFetcher(getAuth) {
  return async (input, init) => {
    const request = new Request(input, init);
    const incoming = new URL(request.url);
    request.signal.throwIfAborted();
    const auth = await getAuth();
    request.signal.throwIfAborted();

    let cfg;
    try {
      cfg = loadConfig(auth?.metadata?.configPath ?? '');
    } catch (error) {
      return errorResponse(400, 'invalid_request_error', error.message, incoming.pathname.includes('/messages'));
    }
    const key = resolveApiKey(auth, cfg);
    if (keyError(key)) {
      return errorResponse(
        401,
        'authentication_error',
        `${cfg.providerName} is not signed in; sign in through Magpie or set ${cfg.apiKeyEnv || 'the API key'} in the environment.`,
        incoming.pathname.includes('/messages'),
      );
    }

    const mapped = route(incoming.pathname, cfg);
    if (!mapped) {
      return errorResponse(404, 'not_found_error', `${cfg.providerName} does not support endpoint: ${incoming.pathname}`);
    }

    let body = request.body;
    if (mapped.modelBody && request.method === 'POST') {
      let payload;
      try {
        payload = JSON.parse(await request.text());
      } catch {
        request.signal.throwIfAborted();
        return errorResponse(400, 'invalid_request_error', 'Request body must be valid JSON.', mapped.messages);
      }
      if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
        return errorResponse(400, 'invalid_request_error', 'Request body must be a JSON object.', mapped.messages);
      }
      const requested = request.headers.get(MODEL_HEADER) || payload.model;
      const selected = cfg.models.find((model) => model.id === requested || model.upstreamId === requested);
      if (!selected) {
        return errorResponse(
          400,
          'invalid_request_error',
          `Model ${String(requested ?? '')} is not configured for provider ${cfg.providerId}.`,
          mapped.messages,
        );
      }
      payload.model = selected.upstreamId;
      body = JSON.stringify(payload);
    }

    request.signal.throwIfAborted();
    const url = new URL(mapped.url);
    url.search = incoming.search;
    return globalThis.fetch(url, {
      method: request.method,
      headers: forwardHeaders(request, key, mapped.messages, cfg),
      body,
      signal: request.signal,
      duplex: 'half',
      redirect: 'error',
    });
  };
}

export async function CustomProviderPlugin() {
  return {
    'chat.headers': async (input, output) => {
      if (input?.provider?.info?.id === defaultConfig.providerId && input?.model?.id && output?.headers) {
        output.headers[MODEL_HEADER] = input.model.id;
      }
    },
    async config(target) {
      target.provider ??= {};
      target.provider[defaultConfig.providerId] = {
        ...(target.provider[defaultConfig.providerId] ?? {}),
        name: defaultConfig.providerName,
        npm: SDKS.chat,
        api: LOGICAL_BASE_URL,
        ...(defaultConfig.websiteUrl ? { website: defaultConfig.websiteUrl } : {}),
        models: Object.fromEntries(defaultConfig.models.map((model) => [model.id, toConfigModel(model)])),
      };
    },
    auth: {
      provider: defaultConfig.providerId,
      keysUrl: defaultConfig.websiteUrl || undefined,
      same(left, right) {
        if (left?.type !== 'api' || right?.type !== 'api') return undefined;
        return left.key === right.key
          && (left.metadata?.configPath ?? '') === (right.metadata?.configPath ?? '');
      },
      methods: [{
        type: 'api',
        label: `${defaultConfig.providerName} API key`,
        prompts: [{
          type: 'text',
          key: 'providerConfig',
          message: 'Provider JSON config file path (leave blank to use the bundled config)',
          placeholder: 'C:\\Users\\<WIN_USER>\\provider-config.json',
          validate: configError,
        }, {
          type: 'password',
          key: 'apiKey',
          message: `Paste the API key for ${defaultConfig.providerName}`,
          validate: keyError,
        }],
        async authorize(inputs = {}) {
          const error = keyError(inputs.apiKey);
          if (error) return { type: 'failed', error };
          let cfg;
          try {
            cfg = loadConfig(configPathFromInput(inputs.providerConfig ?? ''));
          } catch (err) {
            return { type: 'failed', error: err.message };
          }
          return {
            type: 'success',
            key: inputs.apiKey.trim(),
            metadata: {
              configPath: cfg.configPath,
              providerId: cfg.providerId,
              accountId: cfg.accountId,
              projectId: cfg.projectId,
            },
          };
        },
      }],
      async loader(getAuth) {
        const auth = await getAuth();
        const cfg = loadConfig(auth?.metadata?.configPath ?? '');
        if (keyError(resolveApiKey(auth, cfg))) {
          throw Object.assign(
            new Error(`Sign in to ${cfg.providerName} in Magpie or set ${cfg.apiKeyEnv || 'its API key'} in the environment.`),
            { signIn: 'expired' },
          );
        }
        return { baseURL: LOGICAL_BASE_URL, apiKey: '', fetch: createFetcher(getAuth) };
      },
    },
    provider: {
      id: defaultConfig.providerId,
      localModels: true,
      async models(_provider, { auth } = {}) {
        const cfg = loadConfig(auth?.metadata?.configPath ?? '');
        return Object.fromEntries(cfg.models.map((model) => [model.id, toProviderModel(model, cfg.providerId)]));
      },
    },
  };
}
