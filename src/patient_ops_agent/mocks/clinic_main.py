import uvicorn
from patient_ops_agent.settings import Settings
from .clinic_core import ClinicCoreData, create_clinic_core_app
settings = Settings()
settings.validate_storage_configuration()
settings.validate_dynamic_demo_configuration()
app = create_clinic_core_app(ClinicCoreData(database_url=settings.clinic_core_database_url,
                                            dynamic_demo=settings.dynamic_demo))
def run(): uvicorn.run("patient_ops_agent.mocks.clinic_main:app", host="0.0.0.0", port=8002)
