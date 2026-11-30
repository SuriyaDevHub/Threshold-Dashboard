// Thin wrapper over the shared api client, scoped to the rule-designer module.
import { api } from "../../api/client.js";

const MOD = "rule-designer";
const get = (path, params) => api.module(MOD, path, params);
const post = (path, body) => api.module(MOD, path, undefined, { method: "POST", body: JSON.stringify(body) });
const put = (path, body) => api.module(MOD, path, undefined, { method: "PUT", body: JSON.stringify(body) });
const del = (path, params) => api.module(MOD, path, params, { method: "DELETE" });

export const rd = {
  meta: () => get("/meta"),
  dashboard: (product) => get("/dashboard", { product }),
  ruleUsage: (dateFrom, dateTo) => get("/dashboard/rule-usage", { date_from: dateFrom, date_to: dateTo }),

  products: () => get("/products"),
  product: (code) => get(`/products/${code}`),
  createProduct: (actor, role, code, name, description) => post("/products", { actor, role, code, name, description }),
  setProductEnabled: (actor, role, code, enabled) => post(`/products/${code}/enabled`, { actor, role, enabled }),
  setProductMigrationStatus: (actor, role, code, migration_status) =>
    post(`/products/${code}/migration-status`, { actor, role, migration_status }),
  renameProduct: (actor, role, code, newCode) =>
    post(`/products/${code}/rename`, { actor, role, new_code: newCode }),
  deleteProduct: (actor, role, code) => del(`/products/${code}`, { actor, role }),
  productsConsistencyCheck: () => get("/products/consistency-check"),
  evaluateProduct: (code, body) => post(`/products/${code}/evaluate`, body),
  nextRuleId: (code) => get(`/products/${code}/next-rule-id`),

  datasets: () => get("/datasets"),
  datasetSchema: (id) => get(`/datasets/${id}/schema`),
  datasetPreview: (id, limit = 50) => get(`/datasets/${id}/preview`, { limit }),
  uploadDataset: (label, csv_text) => post("/datasets/upload", { label, csv_text }),

  referenceFiles: () => get("/reference-files"),
  referenceFile: (id) => get(`/reference-files/${id}`),
  referenceRows: (id, version, limit = 50) => get(`/reference-files/${id}/rows`, { version, limit }),
  referenceFileUsage: (id) => get(`/reference-files/${id}/usage`),
  uploadReference: (actor, role, name, csv_text) => post("/reference-files/upload", { actor, role, name, csv_text }),
  configureReferenceSource: (actor, role, name, path, fileId, autoRefreshMinutes, xlsxOpts = {}) =>
    post("/reference-files/configure-source", {
      actor, role, name, path, file_id: fileId, auto_refresh_minutes: autoRefreshMinutes,
      sheet_name: xlsxOpts.sheetName || null,
      column_range: xlsxOpts.columnRange || null,
      password_env_var: xlsxOpts.passwordEnvVar || null,
      password: xlsxOpts.password || null,
    }),
  syncReference: (id, actor) => post(`/reference-files/${id}/sync`, { actor }),
  deleteReference: (id, actor) => del(`/reference-files/${id}`, { actor }),
  dayPartitionedColumns: (pathTemplate, dayValue, xlsxOpts = {}) =>
    post("/lookup/day-partitioned/columns", {
      path_template: pathTemplate, day_value: dayValue,
      source_format: xlsxOpts.sourceFormat || null,
      sheet_name: xlsxOpts.sheetName || null,
      column_range: xlsxOpts.columnRange || null,
      password_env_var: xlsxOpts.passwordEnvVar || null,
      password: xlsxOpts.password || null,
      actor: xlsxOpts.actor || null,
    }),

  rules: (product) => get("/rules", { product }),
  rule: (id) => get(`/rules/${id}`),
  createRule: (actor, role, rule) => post("/rules", { actor, role, rule }),
  updateRule: (id, actor, role, rule) => put(`/rules/${id}`, { actor, role, rule }),
  deleteRule: (id, actor, role) => del(`/rules/${id}`, { actor, role }),
  setRuleEnabled: (id, actor, role, enabled) => post(`/rules/${id}/enabled`, { actor, role, enabled }),
  validateRule: (id, actor, role) => post(`/rules/${id}/validate?actor=${encodeURIComponent(actor)}&role=${role}`, {}),

  dryRun: (id, body) => post(`/rules/${id}/dry-run`, body),
  getDryRun: (id) => get(`/dry-runs/${id}`),
  listDryRuns: (ruleId) => get(`/rules/${ruleId}/dry-runs`),

  explanation: (id) => get(`/rules/${id}/explanation`),
  diff: (id, against_version) => get(`/rules/${id}/diff`, { against_version }),

  interpretFreeText: (text, dataset_id) => post("/free-text/interpret", { text, dataset_id }),

  submit: (id, body) => post(`/rules/${id}/submit`, body),
  approve: (id, body) => post(`/rules/${id}/approve`, body),
  reject: (id, body) => post(`/rules/${id}/reject`, body),
  publish: (id, body) => post(`/rules/${id}/publish`, body),
  rollback: (body) => post("/rollback", body),

  versions: (product) => get("/versions", { product }),
  version: (product, v) => get(`/products/${product}/versions/${v}`),
  versionYaml: (product, v) => get(`/products/${product}/versions/${v}/yaml`),

  yamlInspect: (product) => get("/yaml/inspect", { product }),
  yamlCurrent: (product) => get("/yaml/current", { product }),

  audit: (params) => get("/audit", params),
};

export function newId(prefix) {
  return `${prefix}_${Math.random().toString(16).slice(2, 10)}`;
}
