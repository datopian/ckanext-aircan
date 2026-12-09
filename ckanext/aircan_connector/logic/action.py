# encoding: utf-8
import requests
from datetime import date
from ckan.common import config
from ckan.plugins.toolkit import get_action, check_access, asbool
from sqlalchemy import create_engine
import ast

import csv
import hashlib
import io
import logging
import json
import uuid
import datetime
import ckan.lib.jobs as jobs

from ckan.common import request
from ckanext.aircan_connector.lib.airflow import AirflowClient
import ckan.authz as authz
import ckan.logic as logic
import ckan.plugins as p
import ckan.lib.helpers as h
import boto3
from botocore.client import Config
import ckan.lib.uploader as uploader
import os
from ckan.config.middleware import make_app
from ckan.lib.helpers import _get_auto_flask_context  # noqa  we need this for Flask request context
from contextlib import contextmanager

log = logging.getLogger(__name__)

JS_MAX_SAFE_INTEGER = 9_007_199_254_740_991

ValidationError = logic.ValidationError
NotFound = logic.NotFound
_get_or_bust = logic.get_or_bust


NO_SCHEMA_ERROR_MESSAGE = (
    'Resource <a href="{0}">{1}</a> has no schema so cannot be imported into the DataStore.'
    " Please add a Table Schema in the resource schema attribute."
    ' See <a href="https://github.com/datopian/ckanext-aircan#airflow-instance-on-google-composer"> Airflow instance on Google Composer </a>'
    " section in AirCan docs for more."
)


def _get_editor_user_email(context, pacakge_id):
    try:
        package_activities = get_action("package_activity_list")(
            context, {"id": pacakge_id, "limit": 1, "include_hidden_activity": True}
        )
        user_id = package_activities[0].get("user_id")
        user_dict = get_action("user_show")(context, {"id": user_id})
        return user_dict.get("email", False)
    except:
        return False


_NUMERIC_SCHEMA_TYPES = {'number', 'integer', 'float'}


def _parse_table_schema(schema):
    """Return a resource's Table Schema as a dict, or {} if unusable."""
    if isinstance(schema, dict):
        return schema
    if not schema:
        return {}
    try:
        return json.loads(schema)
    except (json.JSONDecodeError, ValueError, TypeError):
        try:
            return ast.literal_eval(schema)
        except Exception:
            return {}


def _numeric_field_names(schema):
    """Names of the fields the precision check can possibly flag."""
    return {
        f.get('name') for f in (_parse_table_schema(schema).get('fields') or [])
        if (f.get('type') or '').lower() in _NUMERIC_SCHEMA_TYPES
    }


def precision_check_fingerprint(resource_hash, schema):
    """Identity of everything the precision verdict depends on.

    Keying the cache on the file hash alone is what made a precision warning
    permanent: the remedy the warning asks for is a *schema* change (retype the
    column to string), which leaves the file -- and so the hash -- untouched.
    The check was therefore skipped forever and the obsolete warning could never
    be cleared. Folding the numeric-typed field set into the key means fixing the
    schema invalidates the cache and the verdict gets recomputed.
    """
    numeric = sorted(
        '{0}:{1}'.format(f.get('name'), (f.get('type') or '').lower())
        for f in (_parse_table_schema(schema).get('fields') or [])
        if (f.get('type') or '').lower() in _NUMERIC_SCHEMA_TYPES
    )
    payload = '{0}|{1}'.format(resource_hash or '', ','.join(numeric))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _store_precision_state(model, resource_id, fingerprint, suspect_fields):
    """Record the precision verdict on the resource's extras.

    Writes extras directly instead of going through resource_update, which would
    re-enter IResourceController.after_resource_update and kick off another full
    re-ingest of the file.
    """
    if model is None or not resource_id:
        return
    try:
        res_obj = model.Resource.get(resource_id)
        if not res_obj:
            return
        extras = dict(res_obj.extras or {})
        if suspect_fields:
            extras['precision_warning'] = ', '.join(sorted(suspect_fields))
        else:
            extras.pop('precision_warning', None)
        extras['precision_check_hash'] = fingerprint
        res_obj.extras = extras
        model.Session.commit()
    except Exception as exc:
        log.warning(
            'Could not update precision state on resource %s: %s', resource_id, exc
        )


def _sample_csv_for_precision_risk(download_href, schema, sample_rows=100):
    """
    Stream the first sample_rows rows of the CSV at download_href.

    Returns:
      list of field names -- those numeric-typed fields whose sampled values
                             exceed JS_MAX_SAFE_INTEGER
      []                  -- checked, definitively nothing at risk
      None                -- could NOT check (no file, unreadable schema,
                             download or decode failure)

    The distinction between [] and None matters: callers clear a stored warning
    on [], and a failed download must never be mistaken for "all clear".
    """
    if not download_href or not schema:
        return None

    schema_dict = _parse_table_schema(schema)
    if not schema_dict:
        return None

    numeric_fields = {
        f['name'] for f in schema_dict.get('fields', [])
        if f.get('type', '').lower() in _NUMERIC_SCHEMA_TYPES
    }

    # No numeric column can hold an oversized value: a definitive all-clear,
    # and the state a resource lands in once its columns have been retyped.
    if not numeric_fields:
        return []

    try:
        response = requests.get(download_href, stream=True, timeout=3)
        response.raise_for_status()

        lines = []
        for raw_line in response.iter_lines():
            line = raw_line.decode('utf-8') if isinstance(raw_line, bytes) else raw_line
            lines.append(line)
            if len(lines) > sample_rows + 1:
                break
        response.close()

        if not lines:
            return None

        reader = csv.DictReader(io.StringIO('\n'.join(lines)))
        suspect = set()

        for row in reader:
            for field_name in numeric_fields - suspect:
                raw = row.get(field_name, '')
                if not raw:
                    continue
                try:
                    val = int(raw)
                except (ValueError, TypeError):
                    try:
                        val = float(raw)
                    except (ValueError, TypeError):
                        continue
                if abs(val) > JS_MAX_SAFE_INTEGER:
                    suspect.add(field_name)

        return list(suspect)

    except Exception as exc:
        log.warning(
            'Could not sample CSV for precision check at %s: %s', download_href, exc
        )
        return None


def upload_to_gcp(download_url, org, pacakge_name, resource):
    """
    Upload to GCP is required if external storage is used.
    Bigquery can fetch only from GCP
    """
    log.info("GCP Here")
    endpoint_url = config.get("ckanext.aircan.bucket_endpoint", "")
    log.info("GCP Here 2")
    access_id = config.get("ckanext.aircan.bucket_access_id", "")
    log.info("GCP Here 3")
    secret = config.get("ckanext.aircan.bucket_access_key", "")
    log.info("GCP Here 4")
    r = requests.get(download_url, stream=True)
    log.info("GCP Here 5")
    s3 = boto3.resource(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=access_id,
        aws_secret_access_key=secret,
        config=Config(signature_version="s3v4"),
    )
    log.info("GCP Here 6")
    bucket_name = config.get("ckan.giftless.bucket", "")
    log.info("GCP Here 7")
    key = (
        org + "/" + pacakge_name + "/" + resource
    )  # key is the name of file on your bucket
    log.info("GCP Here 8")
    try:
        bucket = s3.Bucket(bucket_name)
        bucket.upload_fileobj(r.raw, key)
        log.info("Uploaded to gcp")
    except Exception as e:
        log.error(e)
        pass


def get_resource_signed_url(ckan_resource_url, ckan_api_key):
    log.info("Grabbinb signed url")
    log.info("ckan_resource_url: {}".format(ckan_resource_url))
    log.info("ckan_api_key: {}".format(ckan_api_key))

    try:
        headers = {"Authorization": ckan_api_key}
        download_url = ckan_resource_url
        log.info("Download url: {}".format(download_url))
        download_url_req = requests.get(
            download_url, headers=headers, allow_redirects=False
        )
        download_url = download_url_req.headers["Location"]
        log.info("New Download url: {}".format(download_url))
        return download_url
    except Exception as e:
        pass


def get_api_token(user):
    log.info("Generating aircan token")
    context = {"ignore_auth": True}
    try:
        log.info("Getting token list")
        log.info("user: {}".format(user))
        log.info("Testing")
        # api_tokens = p.toolkit.get_action('api_token_list')(
        #    context, {'user_id': user['name']}
        # )

        # for token in api_tokens:
        #    if token['name'] == 'aircan-token':
        #        p.toolkit.get_action('api_token_revoke')(context, {'jti': token['id']})

        token = p.toolkit.get_action("api_token_create")(
            context, {"user": user["name"], "name": "aircan-token"}
        )
        log.info("aircan token: {}".format(token.get("token")))
        return token.get("token")

    except Exception as e:
        log.error("Failed to generate aircan token")
        log.error(e)


def aircan_submit_job(payload):
    log.info("Starting aircan_submit_job")
    with app_context():
        data_dict = payload["data_dict"]
        res_id = data_dict["resource_id"]
        ckan_resource = data_dict.get("resource_json", {})
        ckan_resource_url = ckan_resource.get("url")
        log.info("ckan_resource_url: {}".format(ckan_resource_url))
        log.info("CKAN RESOURCE: {}".format(ckan_resource))
        ckan_resource_name = ckan_resource.get("name")
        """Sample schema structure we are expecting to receive frfom ckan_resource.get('schema')
            schema = {
                "fields": [
                    {
                        "name": "FID",
                        "title": "FID",
                        "type": "number",
                        "description": "FID`"
                    },
                    {
                        "name": "MktRF",
                        "title": "MktRF",
                        "type": "number",
                        "description": "MktRF`"
                    },
                    {
                        "name": "SMB",
                        "title": "SMB",
                        "type": "number",
                        "description": "SMB`"
                    },
                    {
                        "name": "HML",
                        "title": "HML",
                        "type": "number",
                        "description": "HML`"
                    },
                    {
                        "name": "RF",
                        "title": "RF",
                        "type": "number",
                        "description": "RF`"
                    }
                ]
        }
        """

        table_schema = ckan_resource.get("schema", {})
        # Check if schema is a string
        schema = {}
        if isinstance(table_schema, str):
            try:
                schema = json.loads(table_schema)
            except json.JSONDecodeError:
                # Handle Python dict string representation
                import ast

                schema = ast.literal_eval(table_schema)
        else:
            schema = table_schema

        # create giftless resource file uri to be passed to aircan
        pacakge_name = data_dict["pacakge_name"]
        organization_name = data_dict["organization_name"]
        resource_hash = data_dict["resource_hash"]
        log.info(f"Resource hash: {resource_hash}")
        giftless_bucket = config.get("ckan.giftless.bucket", "")
        external_bucket = config.get("ckan.giftless.external_bucket", False)
        if external_bucket:
            ckan_resource_url = payload["ckan_resource_url"]
            if ckan_resource_url.get("href") is None:
                raise Exception("Resource download spec is not available")
            log.info("Download uri: {}".format(ckan_resource_url))
            upload_to_gcp(
                ckan_resource_url.get("href"),
                organization_name,
                pacakge_name,
                resource_hash,
            )
            log.info("Uploaded to gcp")
        gcs_uri = "gs://%s/%s/%s/%s" % (
            giftless_bucket,
            organization_name,
            pacakge_name,
            resource_hash,
        )
        log.debug("gcs_uri: {}".format(gcs_uri))

        bq_table_name = ckan_resource.get("bq_table_name")
        log.debug("bq_table_name: {}".format(bq_table_name))
        dag_run_id = str(uuid.uuid4())

        try:
            datastore_unique_keys = get_action("datastore_info")(
                {"ignore_auth": True}, {"id": res_id}
            ).get("primary_keys", [])
        except:
            datastore_unique_keys = []

        payload = {
            "dag_run_id": dag_run_id,
            "conf": {
                "resource": {
                    "path": ckan_resource.get("url"),
                    "format": ckan_resource.get("format"),
                    "ckan_resource_id": res_id,
                    "schema": json.dumps(schema),
                    "package_id": ckan_resource.get("package_id"),
                    "datastore_append_or_update": ckan_resource.get(
                        "datastore_append_or_update", False
                    ),
                    "datastore_unique_keys": datastore_unique_keys,
                    "editor_user_email": data_dict.get("editor_user_email"),
                },
                "ckan_config": {
                    "api_key": config.get("ckanext.aircan.api_token"),
                    "site_url": config.get("ckan.site_url"),
                    "ckan_s3_access_key_id": config.get(
                        "ckanext.s3filestore.aws_access_key_id", ""
                    ),
                    "ckan_s3_secret_access_key": config.get(
                        "ckanext.s3filestore.aws_secret_access_key", ""
                    ),
                    "ckan_s3_bucket_name": config.get(
                        "ckanext.s3filestore.aws_bucket_name", ""
                    ),
                    "ckan_s3_storage_path": config.get(
                        "ckanext.s3filestore.aws_storage_path", ""
                    ),
                    "ckan_s3_host_name": config.get(
                        "ckanext.s3filestore.host_name", ""
                    ),
                    "ckan_s3_region_name": config.get(
                        "ckanext.s3filestore.region_name", ""
                    ),
                    "ckan_s3_signature_version": config.get(
                        "ckanext.s3filestore.signature_version", "s3v4"
                    ),
                    "ckan_datastore_postgres_url": config.get(
                        "ckan.datastore.write_url"
                    ),
                    "aircan_load_with_postgres_copy": config.get(
                        "ckanext.aircan.load_with_postgres_copy", False
                    ),
                    "aircan_datastore_chunk_insert_rows_size": config.get(
                        "ckanext.aircan.datastore_chunk_insert_rows_size", 250
                    ),
                    "aircan_append_or_update_datastore": config.get(
                        "ckanext.aircan.append_or_update_datastore", False
                    ),
                    "aircan_notification_to": config.get(
                        "ckanext.aircan.notification_to", "editor"
                    ),
                    "aircan_notificaton_from": config.get(
                        "ckanext.aircan.notification_from", config.get("smtp.mail_from")
                    ),
                    "aircan_notification_subject": config.get(
                        "ckanext.aircan.notification_subject",
                        "[Alert] Data ingestion has failed.",
                    ),
                },
                "big_query": {
                    "gcs_uri": gcs_uri,
                    "bq_project_id": config.get("ckanext.bigquery.project", "NA"),
                    "bq_dataset_id": config.get("ckanext.bigquery.dataset", "NA"),
                    "bq_table_name": bq_table_name,
                },
                "output_bucket": str(date.today()),
            },
        }
        try:
            # Datastore type resource shouldn't trigger airflow DAG.
            if (
                data_dict.get("resource_json")["url_type"] == "datastore"
                or "_datastore_only_resource" in data_dict.get("resource_json")["url"]
            ):
                log.info("Dump files are managed with the Datastore API")
                p.toolkit.get_action("aircan_status_update")(
                    {"ignore_auth": True},
                    {
                        "dag_run_id": dag_run_id,
                        "resource_id": res_id,
                        "state": "complete",
                        "message": "Dump files are managed with the Datastore API",
                        "clear_logs": True,
                    },
                )
                return

            aircan_status = get_action("aircan_status")(
                {"ignore_auth": True}, {"resource_id": ckan_resource["id"]}
            )
            updated = datetime.datetime.strptime(
                aircan_status["last_updated"], "%Y-%m-%dT%H:%M:%S.%f"
            )
            time_since_last_updated = datetime.datetime.utcnow() - updated
            wait_till = datetime.timedelta(minutes=int(10))
            # wait for the next 10 minutes if already submitted.
            if (
                aircan_status.get("status", "") in ["pending", "progress"]
                and time_since_last_updated < wait_till
            ):
                status_msg = "A pending task was found {0} for this resource, so \
                                skipping this duplicate task".format(
                    ckan_resource["id"]
                )
                log.info(status_msg)
                h.flash_error(status_msg)
                return False
        except:
            pass

        log.debug("payload: {}".format(payload))
        dag_name = payload.get("dag_name")
        airflow_client = AirflowClient(config, payload)

        if dag_name:
            airflow_client.dag_id = dag_name

        log.info(
            "Invoking Airflow ({})".format(config.get("ckan.airflow.cloud", "local"))
        )
        response = airflow_client.trigger_dag()

        # Update the aircan run status
        p.toolkit.get_action("aircan_status_update")(
            {"ignore_auth": True},
            {
                "dag_run_id": dag_run_id,
                "resource_id": res_id,
                "state": "pending",
                "message": 'Added to the queue to be processed with run id "{0}"'.format(
                    dag_run_id
                ),
                "clear_logs": True,
            },
        )
        return {"aircan_status": response}

        # except ValueError:
        #    log.error(NO_SCHEMA_ERROR_MESSAGE)
        #    h.flash_error(NO_SCHEMA_ERROR_MESSAGE.format(ckan_resource_url , ckan_resource_name),  allow_html=True)
        # except Exception as e:
        #    return {"success": False, "errors": [e]}


def aircan_submit(context, data_dict):
    log.info("Submitting resource via Aircan")
    check_access("aircan_submit", context, data_dict)
    log.info("Checked access all good")
    # try:
    log.info("Uploading to datastore, maybe?")
    upload_to_datastore = data_dict.get("upload_to_datastore", True)
    if not upload_to_datastore:
        log.debug("Skipping upload to datastore as upload_to_datastore is set to False")
        return

    log.info("Submitting aircan job to CKAN")
    package_name = data_dict.get("package_name")
    editor_user_email = _get_editor_user_email(context, package_name)
    ckan_resource = data_dict.get("resource_json", {})
    ckan_resource_url = get_action("get_resource_download_spec")(
        context, {"resource": ckan_resource}
    )

    # Check a CSV sample for numeric fields holding values past JS MAX_SAFE_INTEGER.
    # The verdict is cached against a fingerprint of the file hash AND the numeric
    # columns, so an unchanged file is not re-downloaded on every save, while a
    # schema fix still forces a re-check (see precision_check_fingerprint).
    resource_id = ckan_resource.get('id')
    current_hash = ckan_resource.get('hash', '')
    download_href = ckan_resource_url.get('href') if isinstance(ckan_resource_url, dict) else None
    fingerprint = precision_check_fingerprint(current_hash, ckan_resource.get('schema', {}))

    skip_check = False
    if resource_id and current_hash:
        try:
            res_obj = context['model'].Resource.get(resource_id)
            if res_obj and res_obj.extras.get('precision_check_hash') == fingerprint:
                skip_check = True  # same file and same numeric columns as last check
        except Exception:
            pass

    if not skip_check:
        suspect_fields = _sample_csv_for_precision_risk(
            download_href,
            ckan_resource.get('schema', {})
        )
        if suspect_fields:
            msg = (
                'Field(s) [{}] must be changed to type "string". '
                'These fields contain identifier values that are too large for numeric types. '
                'When stored as numeric, values may be rounded or altered, leading to loss of data accuracy '
                'and issues in downstream processing. '
                'Please update the schema and resubmit.'
            ).format(', '.join(suspect_fields))
            log.warning(
                'Precision risk detected in resource "%s": %s',
                ckan_resource.get('name', '?'),
                msg,
            )
            h.flash_notice(msg)
            _store_precision_state(
                context.get('model'), resource_id, fingerprint, suspect_fields
            )
        elif suspect_fields is not None:
            # Definitive all-clear -- drop any warning left over from a previous
            # file or from a schema that has since been corrected.
            _store_precision_state(context.get('model'), resource_id, fingerprint, [])
        # suspect_fields is None: the check could not run (no file, unreadable
        # schema, download failure). Leave the stored state alone rather than
        # letting a transient failure read as "all clear".

    dag_name = request.params.get("dag_name")
    job = jobs.enqueue(
        aircan_submit_job,
        [
            {
                "editor_user_email": editor_user_email,
                "data_dict": data_dict,
                "ckan_resource_url": ckan_resource_url,
                "dag_name": dag_name,
            }
        ],
    )
    log.info(
        f"Submitted job {job.id} to CKAN, the job will be processed in the background"
    )
    return {
        "success": True,
        "message": f"Submitted job {job.id} to CKAN, the job will be processed in the background",
    }


def aircan_dag_status(dag_name, dag_run_id):
    client = AirflowClient(config, {})
    if dag_name:
        client.dag_id = dag_name
    return client.get_aircan_report(dag_run_id)


# Fields of an Airflow DAG run that aircan_status may return to its caller.
AIRFLOW_DAG_RUN_PUBLIC_FIELDS = (
    "state", "start_date", "end_date", "logical_date", "execution_date",
    "queued_at",
)


def aircan_status(context, data_dict):
    """Get the status of a aircan job for a certain resource.
    :param resource_id: The resource id of the resource that you want the
        aircan status for.
    :type resource_id: string
    """
    if "id" in data_dict:
        data_dict["resource_id"] = data_dict["id"]
    res_id = _get_or_bust(data_dict, "resource_id")
    check_access("aircan_status", context, data_dict)

    task = p.toolkit.get_action("task_status_show")(
        context, {"entity_id": res_id, "task_type": "aircan", "key": "aircan"}
    )
    return_dict = {
        "status": task["state"],
        "last_updated": task["last_updated"],
        "error": json.loads(task["error"]),
        "value": json.loads(task["value"]),
    }
    return_dict.update(json.loads(task["value"]))
    return_dict.pop("value")
    dag_run_id = return_dict.get("dag_run_id", False)
    if dag_run_id:
        try:
            dag_status = aircan_dag_status(
                config.get(
                    "ckan.airflow.cloud.dag_name", "ckan_api_load_multiple_steps"
                ),
                dag_run_id,
            )["airflow_api_aircan_status"]

            airflow_to_ckan_state = {
                "queued": "pending",
                "running": "progress",
                "success": "complete",
                "failed": "error",
                "up_for_retry": "progress",
                "upstream_failed": "error",
            }
            return_dict["status"] = airflow_to_ckan_state.get(
                dag_status["state"], return_dict["status"]
            )
            # Only copy the run's timing fields. The full DAG run also holds
            # its ``conf``, which carries the CKAN API token and storage
            # credentials sent to Airflow, so it must never reach the caller.
            return_dict.update({
                key: dag_status.get(key)
                for key in AIRFLOW_DAG_RUN_PUBLIC_FIELDS
                if key in dag_status
            })
        except Exception as e:
            log.error(e)
    return return_dict


def aircan_status_update(context, data_dict):
    """Update the aircan dag status for a certain resource.
    :param id: the id of the task status to update
    :type id: string
    :param resource_id:
    :type resource_id: string
    :param message: message string
    :type message: string
    :param state: (optional)
    :type state:
    :param last_updated: (optional)
    :type last_updated:
    :param error: (optional)
    :type error:
    :returns: the updated task status
    :rtype: dictionary
    """

    task_value = data_dict.get("value", {})
    now_date = str(datetime.datetime.utcnow())

    # Update dag_run_id in value
    if data_dict.get("dag_run_id", False):
        task_value.update({"dag_run_id": data_dict.get("dag_run_id")})

    log_item = {"datetime": now_date, "message": data_dict.get("message", "")}
    try:
        old_task_status = p.toolkit.get_action("aircan_status")(
            {"ignore_auth": True}, {"resource_id": data_dict.get("resource_id", "")}
        )

        # Preserve old dag run id if new is not provided
        if not data_dict.get("dag_run_id") and old_task_status.get("dag_run_id", ""):
            task_value.update({"dag_run_id": old_task_status.get("dag_run_id")})

        # Clear log and add new log if clear_logs is true
        if data_dict.get("clear_logs", False):
            old_task_status["logs"] = [log_item]
        # Append new log wihout distorying old one
        elif old_task_status.get("logs", False):
            old_task_status["logs"].append(log_item)

        task_value.update({"logs": old_task_status["logs"]})
    except p.toolkit.ObjectNotFound:
        task_value["logs"] = [log_item]
    task_dict = {
        "entity_id": data_dict.get("resource_id", ""),
        "entity_type": "resource",
        "task_type": "aircan",
        "state": data_dict.get("state", ""),
        "last_updated": data_dict.get("last_updated", now_date),
        "key": "aircan",
        "value": json.dumps(task_value),
        "error": json.dumps(data_dict.get("error", {})),
    }
    authorized = p.toolkit.check_access("package_create", context, data_dict)
    if authorized:
        task_update = p.toolkit.get_action("task_status_update")(
            {"ignore_auth": True}, task_dict
        )
        return task_update
    else:
        raise p.toolkit.NotAuthorized(p.toolkit._("Not Authorized"))


@p.toolkit.chained_action
def datastore_info(up_func, context, data_dict):
    result = up_func(context, data_dict)
    sql_get_unique_key = """
        SELECT
            a.attname AS column_names
        FROM
            pg_class t,
            pg_index idx,
            pg_attribute a
        WHERE
            t.oid = idx.indrelid
            AND a.attrelid = t.oid
            AND a.attnum = ANY(idx.indkey)
            AND t.relkind = 'r'
            AND idx.indisunique = true
            AND idx.indisprimary = false
            AND t.relname = %s
        """
    datatore_connection = config["ckan.datastore.write_url"]
    engine = create_engine(datatore_connection).connect()
    key_parts = engine.execute(sql_get_unique_key, data_dict["id"])
    primary_keys = [x[0] for x in key_parts]
    engine.close()
    result.update({"primary_keys": primary_keys})
    return result


@contextmanager
def app_context():
    context = _get_auto_flask_context()
    try:
        context.push()
        yield context
    finally:
        context.pop()


def aircan_clear_stale_precision_warnings(context, data_dict):
    '''Clear precision warnings that the resource's own schema has outgrown.

    A stored ``precision_warning`` is stale once none of the fields it names are
    numeric in the resource's current Table Schema any more -- i.e. the retype
    the warning asked for has been done, so the values are no longer at risk.
    Those warnings cannot clear themselves on resources whose file never changes
    again, which is why they need sweeping once.

    Extras are written directly, so this does NOT re-ingest anything and does not
    touch BigQuery. Sysadmin only.

    :param resource_id: limit to one resource (optional; default: every resource
        carrying a precision_warning)
    :type resource_id: string
    :param dry_run: report without writing (optional, default True)
    :type dry_run: bool
    '''
    check_access('aircan_clear_stale_precision_warnings', context, data_dict)
    model = context['model']
    dry_run = asbool(data_dict.get('dry_run', True))
    resource_id = data_dict.get('resource_id')

    query = model.Session.query(model.Resource).filter(
        model.Resource.state == 'active'
    )
    if resource_id:
        query = query.filter(model.Resource.id == resource_id)

    stale, still_valid, unreadable = [], [], []
    for res_obj in query:
        extras = dict(res_obj.extras or {})
        warning = extras.get('precision_warning')
        if not warning:
            continue

        entry = {
            'resource_id': res_obj.id,
            'resource_name': res_obj.name,
            'package_id': res_obj.package_id,
            'precision_warning': warning,
        }

        # Read the Table Schema from extras, falling back to resource_show in
        # case a schema is not stored there. Without a readable schema every
        # warning would look resolved and be cleared -- so refuse to judge it
        # instead of guessing, and report it for a human to look at.
        table_schema = _parse_table_schema(extras.get('schema'))
        if not table_schema.get('fields'):
            try:
                shown = get_action('resource_show')(
                    {'model': model, 'ignore_auth': True}, {'id': res_obj.id}
                )
                table_schema = _parse_table_schema(shown.get('schema'))
            except Exception as exc:
                log.warning('Could not load schema for resource %s: %s', res_obj.id, exc)
                table_schema = {}
        if not table_schema.get('fields'):
            entry['reason'] = 'no readable Table Schema; warning left untouched'
            unreadable.append(entry)
            continue

        flagged = {f.strip() for f in warning.split(',') if f.strip()}
        numeric = _numeric_field_names(table_schema)
        unresolved = sorted(flagged & numeric)

        if unresolved:
            # At least one flagged column is still numeric: the warning is real.
            entry['still_numeric'] = unresolved
            still_valid.append(entry)
            continue

        stale.append(entry)
        if not dry_run:
            extras.pop('precision_warning', None)
            # Drop the cache key too, so the next genuine ingest recomputes the
            # verdict from scratch instead of trusting a stale fingerprint.
            extras.pop('precision_check_hash', None)
            res_obj.extras = extras

    if not dry_run and stale:
        model.Session.commit()

    log.info(
        'aircan_clear_stale_precision_warnings: %s stale, %s still valid, '
        '%s unreadable (dry_run=%s)',
        len(stale), len(still_valid), len(unreadable), dry_run,
    )
    return {
        'dry_run': dry_run,
        'cleared_count': 0 if dry_run else len(stale),
        'stale_count': len(stale),
        'stale': stale,
        'still_valid_count': len(still_valid),
        'still_valid': still_valid,
        'unreadable_count': len(unreadable),
        'unreadable': unreadable,
    }


AIRCAN_ERROR_LIST_DEFAULT_LIMIT = 100
AIRCAN_ERROR_LIST_MAX_LIMIT = 1000
# Stored AirCan states that mean the run failed. The BigQuery load records
# "failed"; the datastore loader's failure callback records "error".
AIRCAN_ERROR_STATES = ('error', 'failed')
# Log messages that only say the run failed; the detail is in an earlier log.
GENERIC_FAILURE_MESSAGES = ('Data ingestion has failed.',)


def _as_list(value):
    '''Accept a single value, a comma-separated string or a list.'''
    if value is None or value == '':
        return []
    if isinstance(value, (list, tuple)):
        items = value
    else:
        items = str(value).split(',')
    return [str(v).strip() for v in items if str(v).strip()]


def _parse_since(value):
    '''Parse an ISO 8601 date or datetime into a naive UTC datetime.

    task_status.last_updated is stored as naive UTC, so aware inputs are
    converted to UTC and stripped of their tzinfo before comparing.
    '''
    if value is None or value == '':
        return None
    text = str(value).strip()
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        raise ValidationError({
            'since': ['Expected an ISO 8601 date or datetime, e.g. 2026-11-01'
                      ' or 2026-11-01T09:00:00Z']
        })
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return parsed


def _parse_limit(value, default, maximum, field):
    if value is None or value == '':
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValidationError({field: ['Must be a whole number']})
    if number < 0:
        raise ValidationError({field: ['Must be zero or greater']})
    return min(number, maximum)


def _load_json(text, default):
    if not text:
        return default
    try:
        loaded = json.loads(text)
    except (TypeError, ValueError):
        return default
    return loaded if loaded is not None else default


def _error_message(error):
    if isinstance(error, dict):
        return error.get('message') or None
    if isinstance(error, str):
        return error or None
    return None


def _last_log_message(value):
    logs = value.get('logs') if isinstance(value, dict) else None
    if isinstance(logs, list) and logs:
        last = logs[-1]
        if isinstance(last, dict):
            return last.get('message') or None
    return None


def _failure_log_message(value):
    '''The most recent log message that says why the run failed.'''
    logs = value.get('logs') if isinstance(value, dict) else None
    if not isinstance(logs, list):
        return None
    for item in reversed(logs):
        message = item.get('message') if isinstance(item, dict) else None
        if message and message.strip() not in GENERIC_FAILURE_MESSAGES:
            return message
    return None


def _resolve_organization_ids(model, names_or_ids, field):
    ids = []
    for name_or_id in names_or_ids:
        group = model.Group.get(name_or_id)
        if not group or not group.is_organization:
            raise ValidationError({field: ['Organization not found: {0}'.format(name_or_id)]})
        ids.append(group.id)
    return ids


@p.toolkit.side_effect_free
def aircan_error_list(context, data_dict):
    '''List resources whose latest AirCan run ended in an error.

    A run counts as an error when its stored state is ``error`` or ``failed``
    (the BigQuery load records ``failed``). When the run stored no error
    message, ``error_message`` is the latest log message that explains it.

    Reads the AirCan state CKAN stores for every resource (the ``task_status``
    rows written by ``aircan_status_update`` from the Airflow callbacks), so a
    single call covers the whole portal and Airflow is not queried. Use
    ``aircan_status`` on a resource to get its live Airflow state and full logs.

    Sysadmins see every resource. Other logged-in users only see resources in
    organizations where they can edit datasets.

    :param since: only errors last updated at or after this ISO 8601 date or
        datetime (UTC), e.g. ``2026-11-01`` (optional)
    :type since: string
    :param organization: only these organizations, by name or id; a list or a
        comma-separated string (optional)
    :type organization: list or string
    :param exclude_organization: leave out these organizations, by name or id;
        a list or a comma-separated string (optional)
    :type exclude_organization: list or string
    :param limit: maximum number of results (optional, default 100, max 1000)
    :type limit: int
    :param offset: number of results to skip (optional, default 0)
    :type offset: int
    :returns: ``count`` (total matching errors) and ``results``, newest first
    :rtype: dictionary
    '''
    check_access('aircan_error_list', context, data_dict)
    model = context['model']

    since = _parse_since(data_dict.get('since'))
    limit = _parse_limit(
        data_dict.get('limit'), AIRCAN_ERROR_LIST_DEFAULT_LIMIT,
        AIRCAN_ERROR_LIST_MAX_LIMIT, 'limit',
    )
    offset = _parse_limit(data_dict.get('offset'), 0, float('inf'), 'offset')
    include_orgs = _resolve_organization_ids(
        model, _as_list(data_dict.get('organization')), 'organization'
    )
    exclude_orgs = _resolve_organization_ids(
        model, _as_list(data_dict.get('exclude_organization')), 'exclude_organization'
    )

    query = (
        model.Session.query(model.TaskStatus, model.Resource, model.Package, model.Group)
        .join(model.Resource, model.Resource.id == model.TaskStatus.entity_id)
        .join(model.Package, model.Package.id == model.Resource.package_id)
        .outerjoin(model.Group, model.Group.id == model.Package.owner_org)
        .filter(model.TaskStatus.task_type == 'aircan')
        .filter(model.TaskStatus.key == 'aircan')
        .filter(model.TaskStatus.state.in_(AIRCAN_ERROR_STATES))
        .filter(model.Resource.state == 'active')
        .filter(model.Package.state == 'active')
    )

    user = context.get('user')
    if not authz.is_sysadmin(user):
        editable = get_action('organization_list_for_user')(
            {'model': model, 'user': user},
            {'permission': 'update_dataset', 'include_dataset_count': False},
        )
        editable_ids = [org['id'] for org in editable]
        if not editable_ids:
            return {'count': 0, 'results': []}
        query = query.filter(model.Package.owner_org.in_(editable_ids))

    if include_orgs:
        query = query.filter(model.Package.owner_org.in_(include_orgs))
    if exclude_orgs:
        query = query.filter(
            (model.Package.owner_org.is_(None))
            | (~model.Package.owner_org.in_(exclude_orgs))
        )
    if since is not None:
        query = query.filter(model.TaskStatus.last_updated >= since)

    count = query.count()
    rows = (
        query.order_by(model.TaskStatus.last_updated.desc(), model.Resource.id)
        .offset(offset)
        .limit(limit)
        .all()
    )

    results = []
    for task, res, pkg, org in rows:
        value = _load_json(task.value, {})
        error = _load_json(task.error, {})
        results.append({
            'resource_id': res.id,
            'resource_name': res.name,
            'resource_url': p.toolkit.url_for(
                'resource.read', id=pkg.name, resource_id=res.id, _external=True
            ),
            'package_id': pkg.id,
            'package_name': pkg.name,
            'package_title': pkg.title,
            'package_url': p.toolkit.url_for(
                'dataset.read', id=pkg.name, _external=True
            ),
            'private': bool(pkg.private),
            'organization': org.name if org else None,
            'organization_title': org.title if org else None,
            'status': task.state,
            'last_updated': task.last_updated.isoformat() if task.last_updated else None,
            'error_message': _error_message(error) or _failure_log_message(value),
            'last_log_message': _last_log_message(value),
            'dag_run_id': value.get('dag_run_id') if isinstance(value, dict) else None,
        })

    return {'count': count, 'results': results}
