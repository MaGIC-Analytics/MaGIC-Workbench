#!/usr/bin/env Rscript

# MOCK_R_ANNDATA: reads the AnnData checkpoint of a mock_py_gpu bundle natively with anndataR
# (no Python) and writes one bundle directory <prefix>.mock_r_anndata/ (manifest schema 1.1):
#   tables/<prefix>.cluster_summary.tsv  per cluster: cells, total counts (the sum of X), mean
#                                        counts per cell
#   tables/<prefix>.r_session.tsv        how the checkpoint was read: R and package versions,
#                                        whether obs n_counts equals the row sums of X, and
#                                        whether an embedded Python was ever initialised
#   manifest.json
#
# Option (ext.args): --cluster_key NAME, the obs column to group by (default cluster).
#
# Nextflow renders this file as a template before R runs it: the script therefore uses no
# dollar sign and no backslash of its own (tab and newline come from intToUtf8()).

options(warn = 1, stringsAsFactors = FALSE)
TAB <- intToUtf8(9L)
NL <- intToUtf8(10L)

fail <- function(...) {
    cat("MOCK_R_ANNDATA error: ", ..., NL, sep = "", file = stderr())
    quit(status = 1)
}

# ---------------------------------------------------------------------------------------------
# Values from Nextflow
# ---------------------------------------------------------------------------------------------
analysis_id <- "${meta.id}"
prefix <- "${prefix}"
source_bundle <- "${bundle}"
process_name <- "${task.process}"
args_text <- r"---(${task.ext.args ?: ''})---"

id_ok <- function(x) nchar(x) >= 1 && nchar(x) <= 64 && !grepl("[^A-Za-z0-9_.-]", x)
if (!id_ok(analysis_id)) fail("meta.id must be 1 to 64 letters, digits, _ . -")
if (!id_ok(prefix)) fail("the prefix must be 1 to 64 letters, digits, _ . -")

cluster_key <- "cluster"
words <- strsplit(trimws(args_text), "[[:space:]]+")[[1]]
words <- words[nzchar(words)]
if (length(words) %% 2 != 0) fail("ext.args must be --key value pairs, got: ", args_text)
for (i in seq_len(length(words) %/% 2) * 2 - 1) {
    key <- words[i]
    value <- words[i + 1]
    if (key != "--cluster_key") fail("unknown option ", key, " (allowed: --cluster_key)")
    if (nchar(value) > 64 || !grepl("^[A-Za-z_]", value) || grepl("[^A-Za-z0-9_]", value)) {
        fail("--cluster_key must be a column name of letters, digits and _")
    }
    cluster_key <- value
}

# ---------------------------------------------------------------------------------------------
# The checkpoint, found through the source bundle's manifest
# ---------------------------------------------------------------------------------------------
manifest_file <- file.path(source_bundle, "manifest.json")
if (!file.exists(manifest_file)) fail("the input bundle ", source_bundle, " has no manifest.json")
source_manifest <- jsonlite::fromJSON(manifest_file, simplifyVector = FALSE)
checkpoints <- Filter(function(a) identical(a[["kind"]], "checkpoint"), source_manifest[["artifacts"]])
if (length(checkpoints) != 1) fail("the input bundle must list exactly one artifact of kind checkpoint")
adata <- anndataR::read_h5ad(file.path(source_bundle, checkpoints[[1]][["path"]]), as = "InMemoryAnnData")

obs <- adata[["obs"]]
if (!cluster_key %in% names(obs)) fail("the checkpoint has no obs column ", cluster_key)
cluster <- as.factor(obs[[cluster_key]])
row_totals <- Matrix::rowSums(adata[["X"]])

summary_rows <- lapply(levels(cluster), function(cl) {
    keep <- cluster == cl
    data.frame(
        cluster = cl,
        n_cells = sum(keep),
        total_counts = format(round(sum(row_totals[keep])), scientific = FALSE, trim = TRUE),
        mean_counts = sprintf("%.4f", if (any(keep)) mean(row_totals[keep]) else 0)
    )
})
summary_table <- do.call(rbind, summary_rows)

n_counts_match <- "n_counts" %in% names(obs) && isTRUE(all(obs[["n_counts"]] == round(row_totals)))
# reticulate comes with anndataR as a dependency; asking it without initialising shows that
# reading the checkpoint never started a Python interpreter.
python_initialised <- reticulate::py_available(initialize = FALSE)
session <- data.frame(
    item = c("r_version", "anndatar_version", "rhdf5_version", "n_obs", "n_vars", "cluster_key",
             "obs_n_counts_equal_row_sums", "python_initialised", "python_on_path"),
    value = c(
        paste(R.version[["major"]], R.version[["minor"]], sep = "."),
        as.character(packageVersion("anndataR")),
        as.character(packageVersion("rhdf5")),
        adata[["n_obs"]](),
        adata[["n_vars"]](),
        cluster_key,
        tolower(as.character(n_counts_match)),
        tolower(as.character(python_initialised)),
        tolower(as.character(nzchar(Sys.which("python3")) || nzchar(Sys.which("python"))))
    )
)

# ---------------------------------------------------------------------------------------------
# The bundle
# ---------------------------------------------------------------------------------------------
module <- "mock_r_anndata"
out <- paste0(prefix, ".", module)
dir.create(file.path(out, "tables"), recursive = TRUE, showWarnings = FALSE)
summary_path <- paste0("tables/", prefix, ".cluster_summary.tsv")
session_path <- paste0("tables/", prefix, ".r_session.tsv")
write.table(summary_table, file.path(out, summary_path), sep = TAB, quote = FALSE, row.names = FALSE)
write.table(session, file.path(out, session_path), sep = TAB, quote = FALSE, row.names = FALSE)

artifact <- function(kind, path, title, caption) {
    list(id = paste0(module, ".", kind), type = "table", format = "tsv", path = path, section = "single_cell",
         kind = kind, contrast_id = NULL, title = title, caption = caption)
}
manifest <- list(
    schema_version = "1.1",
    module = module,
    analysis_id = analysis_id,
    status = "ok",
    status_reason = NULL,
    params = list(source_module = source_manifest[["module"]], cluster_key = cluster_key),
    artifacts = list(
        artifact("cluster_summary", summary_path, "Counts per cluster",
                 "Cells, total counts and mean counts per cell in each cluster, read from the AnnData checkpoint with anndataR."),
        artifact("r_session", session_path, "R session record",
                 "Versions used to read the checkpoint, and whether a Python interpreter was initialised.")
    ),
    metrics = list(n_cells = adata[["n_obs"]](), n_genes = adata[["n_vars"]]()),
    warnings = I(character(0))
)
writeLines(jsonlite::toJSON(manifest, auto_unbox = TRUE, null = "null", pretty = 2, digits = NA),
           file.path(out, "manifest.json"))
cat("MOCK_R_ANNDATA: ", adata[["n_obs"]](), " cells, ", nlevels(cluster), " clusters; Python initialised: ",
    python_initialised, NL, sep = "")

# ---------------------------------------------------------------------------------------------
# versions.yml
# ---------------------------------------------------------------------------------------------
writeLines(c(
    paste0(intToUtf8(34L), process_name, intToUtf8(34L), ":"),
    paste0("    r-base: ", paste(R.version[["major"]], R.version[["minor"]], sep = ".")),
    paste0("    bioconductor-anndatar: ", as.character(packageVersion("anndataR"))),
    paste0("    bioconductor-rhdf5: ", as.character(packageVersion("rhdf5"))),
    paste0("    r-jsonlite: ", as.character(packageVersion("jsonlite")))
), "versions.yml")
