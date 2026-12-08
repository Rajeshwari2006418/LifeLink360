void setup() {
  Serial.begin(115200);

  Serial.println("================================");
  Serial.println("SMART AMBULANCE TEST");
  Serial.println("ESP32-S3 WORKING");
  Serial.println("================================");
}

void loop() {
  delay(1000);
  Serial.println("System is running...");
}