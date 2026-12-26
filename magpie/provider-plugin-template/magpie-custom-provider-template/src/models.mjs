export const SDKS = Object.freeze({
  responses: '@ai-sdk/openai',
  messages: '@ai-sdk/anthropic',
  chat: '@ai-sdk/openai-compatible',
});

export const DEFAULT_PROVIDER_ID = 'custom-provider';
export const DEFAULT_PROVIDER_NAME = 'Custom Provider';
export const LOGICAL_BASE_URL = 'http://custom-provider.invalid/v1';

const INPUT_KINDS = ['text', 'image', 'audio', 'video', 'pdf'];

function flags(kinds) {
  return Object.fromEntries(
    INPUT_KINDS.map((kind) => [kind, kinds.includes(kind)]),
  );
}

export function buildModels(config) {
  if (!Array.isArray(config?.models) || config.models.length === 0) {
    throw new Error('config.json must contain a non-empty "models" array.');
  }
  const seenIds = new Set();
  const aliasCounts = new Map();

  for (const entry of config.models) {
    if (!entry || typeof entry !== 'object') {
      throw new Error('Each model entry must be an object.');
    }
    const upstreamId = typeof entry.model === 'string' ? entry.model.trim() : '';
    const rawId = typeof entry.id === 'string' ? entry.id.trim() : upstreamId;
    if (!rawId) {
      throw new Error('Each model entry requires a non-empty "model" (upstream model id) or "id".');
    }
    if (seenIds.has(rawId)) throw new Error(`Duplicate model id: ${rawId}`);
    seenIds.add(rawId);
    const alias = typeof entry.alias === 'string' && entry.alias.trim() ? entry.alias.trim() : rawId;
    if (!/^[a-z0-9][a-z0-9._-]*$/i.test(alias)) {
      throw new Error(`Model ${rawId}: "alias" must be a readable model identifier without spaces or slashes.`);
    }
    if (entry.displayName !== undefined
      && (typeof entry.displayName !== 'string' || !entry.displayName.trim())) {
      throw new Error(`Model ${rawId}: "displayName" must be a non-empty string when provided.`);
    }
    aliasCounts.set(alias, (aliasCounts.get(alias) ?? 0) + 1);
  }

  const usedIds = new Set();
  return config.models.map((entry) => {
    const upstreamId = (typeof entry.model === 'string' && entry.model.trim()) || entry.id.trim();
    const alias = (typeof entry.alias === 'string' && entry.alias.trim()) || entry.id?.trim() || upstreamId;
    const protocols = entry.protocols ?? ['chat'];
    const input = entry.input ?? ['text'];
    if (!Array.isArray(protocols) || protocols.length === 0
      || protocols.some((protocol) => !Object.hasOwn(SDKS, protocol))) {
      throw new Error(`Model ${alias}: "protocols" may only contain responses, messages, chat.`);
    }
    if (!Array.isArray(input) || input.length === 0
      || input.some((kind) => !INPUT_KINDS.includes(kind))) {
      throw new Error(`Model ${alias}: "input" modalities must be a subset of ${INPUT_KINDS.join(', ')}.`);
    }
    const context = entry.context ?? 0;
    const output = entry.output ?? 0;
    if (![context, output].every((value) => Number.isSafeInteger(value) && value >= 0)) {
      throw new Error(`Model ${alias}: "context" and "output" must be non-negative integers.`);
    }
    const family = typeof entry.family === 'string' && entry.family.trim() ? entry.family.trim() : 'Custom';
    const sdks = [...new Set(protocols)].map((protocol) => SDKS[protocol]);
    const suffix = aliasCounts.get(alias) > 1 ? upstreamId.split(/[._-]/).at(-1) || upstreamId : '';
    const id = suffix ? `${alias}-${suffix}` : alias;
    if (usedIds.has(id)) throw new Error(`Duplicate Magpie model id: ${id}; give models distinct aliases.`);
    usedIds.add(id);
    const baseName = entry.displayName?.trim() || alias;
    return {
      id,
      upstreamId,
      name: suffix ? `${baseName} · ${suffix}` : baseName,
      family,
      context,
      output,
      input,
      reasoning: Boolean(entry.reasoning),
      npm: sdks[0],
      also: sdks.slice(1),
    };
  });
}

export function toConfigModel(model) {
  return {
    id: model.upstreamId,
    name: model.name,
    tag: model.family,
    former: [model.upstreamId],
    limit: { context: model.context, output: model.output },
    tool_call: true,
    attachment: model.input.includes('image') || model.input.includes('pdf'),
    reasoning: model.reasoning,
    modalities: { input: model.input, output: ['text'] },
    provider: { npm: model.npm, api: LOGICAL_BASE_URL },
    ...(model.also.length ? { also: model.also } : {}),
  };
}

export function toProviderModel(model, providerId) {
  return {
    id: model.id,
    providerID: providerId,
    name: model.name,
    api: { id: model.upstreamId, url: LOGICAL_BASE_URL, npm: model.npm },
    tag: model.family,
    former: [model.upstreamId],
    status: 'active',
    headers: {},
    options: {},
    limit: { context: model.context, output: model.output },
    capabilities: {
      temperature: true,
      reasoning: model.reasoning,
      attachment: model.input.includes('image') || model.input.includes('pdf'),
      toolcall: true,
      input: flags(model.input),
      output: flags(['text']),
      interleaved: false,
    },
    release_date: '',
    variants: {},
    free: false,
    ...(model.also.length ? { also: model.also } : {}),
  };
}
