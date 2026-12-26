import { existsSync, readFileSync } from 'node:fs';
import { dirname, isAbsolute, join, normalize } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  DEFAULT_PROVIDER_ID,
  DEFAULT_PROVIDER_NAME,
  buildModels,
} from './models.mjs';

const PLUGIN_ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const DEFAULT_BASE_URL = 'https://api.example.com/v1';
const ENV_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;
const HEADER_NAME_RE = /^[A-Za-z0-9!#$%&'*+.^_`|~-]+$/;

export function configPathFromInput(value = '') {
  if (typeof value !== 'string') throw new Error('Config file path must be a string.');
  const cleaned = value.trim().replace(/^"(.*)"$/, '$1');
  if (!cleaned) return '';
  if (!isAbsolute(cleaned)) {
    throw new Error('Enter the full path of a provider JSON config file, or leave blank for the bundled config.');
  }
  return normalize(cleaned);
}

function bundledConfigPath() {
  const local = join(PLUGIN_ROOT, 'config.json');
  if (existsSync(local)) return local;
  return join(PLUGIN_ROOT, 'config.example.json');
}

function validateUrl(value, fallback, label) {
  let url;
  try {
    url = new URL(value ?? fallback);
  } catch {
    throw new Error(`${label} must be a valid URL.`);
  }
  const loopback = ['127.0.0.1', 'localhost', '::1', '[::1]'].includes(url.hostname);
  if ((url.protocol !== 'https:' && !(url.protocol === 'http:' && loopback))
    || url.username || url.password || url.search || url.hash) {
    throw new Error(`${label} must be an HTTPS URL without credentials, query string, or fragment (HTTP is allowed only for loopback).`);
  }
  return url.href.replace(/\/+$/, '');
}

function validateHeaders(raw, label) {
  const result = {};
  if (raw === undefined || raw === null) return result;
  if (typeof raw !== 'object' || Array.isArray(raw)) {
    throw new Error(`${label} must be an object mapping header names to string values.`);
  }
  for (const [name, value] of Object.entries(raw)) {
    if (!HEADER_NAME_RE.test(name)) throw new Error(`${label}: invalid header name ${JSON.stringify(name)}.`);
    if (typeof value !== 'string' || /[\r\n]/.test(value)) {
      throw new Error(`${label}: header ${name} must be a single-line string.`);
    }
    result[name] = value;
  }
  return result;
}

export function loadConfig(inputPath = '') {
  const explicit = configPathFromInput(inputPath);
  const path = explicit || bundledConfigPath();
  let raw;
  try {
    raw = JSON.parse(readFileSync(path, 'utf8'));
  } catch (error) {
    if (error instanceof SyntaxError) throw new Error('Provider config file is not valid JSON.');
    throw new Error(`Cannot read provider config file: ${path}`);
  }
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw new Error('Provider config must be a JSON object with a "models" array.');
  }

  const providerId = typeof raw.providerId === 'string' && raw.providerId.trim()
    ? raw.providerId.trim() : DEFAULT_PROVIDER_ID;
  if (!/^[a-z0-9][a-z0-9._-]*$/i.test(providerId)) {
    throw new Error('providerId must contain only letters, digits, dots, underscores, or hyphens.');
  }
  const providerName = typeof raw.providerName === 'string' && raw.providerName.trim()
    ? raw.providerName.trim() : DEFAULT_PROVIDER_NAME;
  const apiKeyEnv = typeof raw.apiKeyEnv === 'string' ? raw.apiKeyEnv.trim() : '';
  if (apiKeyEnv && !ENV_NAME_RE.test(apiKeyEnv)) {
    throw new Error('apiKeyEnv must be a valid environment variable name.');
  }
  const accountId = typeof raw.accountId === 'string' ? raw.accountId.trim() : '';
  const projectId = typeof raw.projectId === 'string' ? raw.projectId.trim() : '';
  const headerNames = raw.headerNames && typeof raw.headerNames === 'object' && !Array.isArray(raw.headerNames)
    ? raw.headerNames : {};
  for (const key of ['account', 'project']) {
    if (headerNames[key] !== undefined && !HEADER_NAME_RE.test(String(headerNames[key]))) {
      throw new Error(`headerNames.${key} must be a valid HTTP header name.`);
    }
  }
  const extraHeaders = validateHeaders(raw.extraHeaders, 'extraHeaders');
  const websiteUrl = typeof raw.websiteUrl === 'string' ? raw.websiteUrl.trim() : '';

  const apiBase = validateUrl(raw.apiBaseUrl, DEFAULT_BASE_URL, 'apiBaseUrl');
  const messagesBase = raw.messagesBaseUrl !== undefined && raw.messagesBaseUrl !== null && raw.messagesBaseUrl !== ''
    ? validateUrl(raw.messagesBaseUrl, apiBase, 'messagesBaseUrl')
    : apiBase;

  return {
    configPath: explicit,
    resolvedConfigPath: path,
    providerId,
    providerName,
    apiKeyEnv,
    accountId,
    projectId,
    headerNames: {
      account: headerNames.account || '',
      project: headerNames.project || '',
    },
    extraHeaders,
    websiteUrl,
    apiBase,
    messagesBase,
    models: buildModels(raw),
  };
}
